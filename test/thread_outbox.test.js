'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { createThreadOutbox } = require('../renderer/next/thread_outbox');
const wire = require('../pentacle-chat-core/tests/fixtures/thread-wire-v1.json');

class FixtureStore {
  data = new Map();
  tail = Promise.resolve();
  failCommit = false;
  transact(fn) {
    const work = this.tail.then(async () => {
      const next = new Map([...this.data].map(([key, value]) => [key, structuredClone(value)]));
      const value = await fn({ get: async key => next.get(key), put: async (key, item) => { next.set(key, structuredClone(item)); } });
      if (this.failCommit) throw new Error('commit failed');
      this.data = next; return value;
    });
    this.tail = work.catch(() => {});
    return work;
  }
}
const base = () => ({ thread_id: wire.append_request.thread_id, request_id: wire.append_request.request_id,
  input: wire.append_request.input, expected_lead: { ...wire.append_request.expected_lead } });
const status = state => ({ type: 'thread_ledger.thread.append.status.ok', thread_id: base().thread_id,
  request_id: 'read-1', original_request_id: base().request_id, state,
  ...(state === 'unknown' ? {} : { dispatch_id: 'fixture-dispatch' }) });

test('drafts are exact, separate by injected scope, client and thread, and never send on read', async () => {
  const store = new FixtureStore(), first = createThreadOutbox({ store, scope: 'scope-a', clientId: 'client-a' });
  const otherScope = createThreadOutbox({ store, scope: 'scope-b', clientId: 'client-a' });
  const otherClient = createThreadOutbox({ store, scope: 'scope-a', clientId: 'client-b' });
  const text = '  first line\nsecond line  ';
  await first.saveDraft('thread-a', text);
  assert.equal(await first.readDraft('thread-a'), text);
  assert.equal(await first.readDraft('thread-b'), null);
  assert.equal(await otherScope.readDraft('thread-a'), null);
  assert.equal(await otherClient.readDraft('thread-a'), null);
  assert.throws(() => createThreadOutbox({ store, scope: '', clientId: 'client-a' }), /required/);
});

test('reopen discovers only the original scope, client and thread without resending', async () => {
  const store = new FixtureStore(), box = createThreadOutbox({ store, scope: 'scope-a', clientId: 'client-a' });
  const original = base();
  await box.persistConfirmedIntent(original, { confirmed: true, requireNew: true });
  await assert.rejects(box.persistConfirmedIntent(original, { confirmed: true, requireNew: true }), /already exists/);
  const reopened = createThreadOutbox({ store, scope: 'scope-a', clientId: 'client-a' });
  assert.deepEqual(await reopened.listIntents(original.thread_id), [{ intent: original, state: 'pending', dispatchId: null, started: false }]);
  assert.deepEqual(await reopened.listIntents('other'), []);
  assert.deepEqual(await createThreadOutbox({ store, scope: 'scope-b', clientId: 'client-a' }).listIntents(original.thread_id), []);
  assert.deepEqual(await createThreadOutbox({ store, scope: 'scope-a', clientId: 'client-b' }).listIntents(original.thread_id), []);
});

test('intent commit retires only its matching draft version, including same-text later edits', async () => {
  const store = new FixtureStore(), box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  const original = base(), first = await box.saveDraft(original.thread_id, original.input);
  const newer = await box.saveDraft(original.thread_id, original.input);
  await box.persistConfirmedIntent(original, { confirmed: true, draftVersion: first });
  assert.deepEqual(await box.readDraftSnapshot(original.thread_id), { text: original.input, version: newer });
  const second = { ...original, request_id: 'second' };
  store.failCommit = true;
  await assert.rejects(box.persistConfirmedIntent(second, { confirmed: true, draftVersion: newer }), /commit failed/);
  store.failCommit = false;
  assert.deepEqual(await box.readDraftSnapshot(original.thread_id), { text: original.input, version: newer });
  assert.equal(await box.readIntent(original.thread_id, 'second'), null);
  await box.persistConfirmedIntent(second, { confirmed: true, draftVersion: newer });
  assert.deepEqual(await box.readDraftSnapshot(original.thread_id), { text: '', version: newer + 1 });
});

test('explicit Send persists an immutable intent before return; conflicts and failure do not create a new intent', async () => {
  const store = new FixtureStore(), box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  const original = base();
  await assert.rejects(box.persistConfirmedIntent(original), /Explicit Send/);
  assert.equal(await box.readIntent(original.thread_id, original.request_id), null);
  store.failCommit = true;
  await assert.rejects(box.persistConfirmedIntent(original, { confirmed: true }), /commit failed/);
  store.failCommit = false;
  assert.equal(await box.readIntent(original.thread_id, original.request_id), null);
  const saved = await box.persistConfirmedIntent(original, { confirmed: true });
  original.input = 'changed'; original.expected_lead.generation = 'changed';
  assert.deepEqual(saved, base()); assert.equal(Object.isFrozen(saved.expected_lead), true);
  assert.deepEqual(await box.persistConfirmedIntent(base(), { confirmed: true }), saved);
  for (const changed of [{ ...base(), input: 'changed' }, { ...base(), thread_id: 'other' },
    { ...base(), expected_lead: { ...base().expected_lead, generation: 'other' } }]) {
    await assert.rejects(box.persistConfirmedIntent(changed, { confirmed: true }), /conflict/);
  }
  assert.equal(await box.readIntent('other', base().request_id), null);
});

test('only a matched explicit not-delivered retry atomically claims one same-destination successor', async () => {
  const store = new FixtureStore(), box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  const original = base(); await box.persistConfirmedIntent(original, { confirmed: true });
  await box.markTransportStarted({ threadId: original.thread_id, requestId: original.request_id });
  const common = { threadId: original.thread_id, originalRequestId: original.request_id,
    statusRequestId: 'read-1', response: status('not_delivered'), confirmed: true };
  await box.reserveStatusRead(common);
  await box.recordStatus({ threadId: original.thread_id, originalRequestId: original.request_id,
    statusRequestId: 'read-1', response: common.response });
  for (const state of ['unknown', 'admitted', 'delivered', 'answered', 'failed_after_delivery']) {
    await assert.rejects(box.persistConfirmedRetry({ ...common, response: status(state), newRequestId: `next-${state}` }), /retry/i);
  }
  await assert.rejects(box.persistConfirmedRetry({ ...common, response: { ...common.response, thread_id: 'other' }, newRequestId: 'bad' }), /retry/i);
  await assert.rejects(box.persistConfirmedRetry({ ...common, confirmed: false, newRequestId: 'bad' }), /retry/i);
  const results = await Promise.allSettled([
    box.persistConfirmedRetry({ ...common, newRequestId: 'next-one' }),
    box.persistConfirmedRetry({ ...common, newRequestId: 'next-two' }),
  ]);
  assert.equal(results.filter(item => item.status === 'fulfilled').length, 1);
  assert.equal(results.filter(item => item.status === 'rejected').length, 1);
  const winner = results.find(item => item.status === 'fulfilled').value;
  assert.equal(winner.thread_id, original.thread_id); assert.equal(winner.input, original.input);
  assert.deepEqual(winner.expected_lead, original.expected_lead); assert.equal(winner.retry_of, original.request_id);
  assert.notEqual(winner.request_id, original.request_id);
  assert.deepEqual(await box.persistConfirmedRetry({ ...common, newRequestId: winner.request_id }), winner);
});

test('dispatch identity is pinned atomically and missing or changed evidence never advances', async () => {
  const store = new FixtureStore(), box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  const original = base(); await box.persistConfirmedIntent(original, { confirmed: true });
  await box.markTransportStarted({ threadId: original.thread_id, requestId: original.request_id });
  const initial = { ...wire.append, dispatch_id: 'fixture-dispatch' };
  await assert.rejects(box.recordAppend({ threadId: original.thread_id, requestId: original.request_id,
    response: { ...initial, dispatch_id: undefined } }), /evidence/);
  assert.equal((await box.readStatus(original.thread_id, original.request_id)).state, 'pending');
  await box.recordAppend({ threadId: original.thread_id, requestId: original.request_id, response: initial });
  assert.equal((await box.readStatus(original.thread_id, original.request_id)).dispatchId, 'fixture-dispatch');
  const bad = { ...status('delivered'), request_id: 'read-bad', dispatch_id: 'different' };
  await box.reserveStatusRead({ threadId: original.thread_id, originalRequestId: original.request_id, statusRequestId: 'read-bad' });
  await assert.rejects(box.recordStatus({ threadId: original.thread_id, originalRequestId: original.request_id,
    statusRequestId: 'read-bad', response: bad }), /evidence/);
  const missing = { ...status('delivered'), request_id: 'read-missing', dispatch_id: undefined };
  await box.reserveStatusRead({ threadId: original.thread_id, originalRequestId: original.request_id, statusRequestId: 'read-missing' });
  await assert.rejects(box.recordStatus({ threadId: original.thread_id, originalRequestId: original.request_id,
    statusRequestId: 'read-missing', response: missing }), /evidence/);
  assert.equal((await box.readStatus(original.thread_id, original.request_id)).state, 'admitted');
  const good = { ...status('delivered'), request_id: 'read-good' };
  await box.reserveStatusRead({ threadId: original.thread_id, originalRequestId: original.request_id, statusRequestId: 'read-good' });
  await box.recordStatus({ threadId: original.thread_id, originalRequestId: original.request_id,
    statusRequestId: 'read-good', response: good });
  assert.equal((await box.readStatus(original.thread_id, original.request_id)).state, 'delivered');
  const contradictory = { ...status('not_delivered'), request_id: 'read-contradiction' };
  await box.reserveStatusRead({ threadId: original.thread_id, originalRequestId: original.request_id, statusRequestId: 'read-contradiction' });
  await assert.rejects(box.recordStatus({ threadId: original.thread_id, originalRequestId: original.request_id,
    statusRequestId: 'read-contradiction', response: contradictory }), /conflicting/i);
  assert.equal((await box.readStatus(original.thread_id, original.request_id)).state, 'delivered');
});

test('only an exact request-bound pre-admission stale-lead refusal resolves the saved attempt', async () => {
  const store = new FixtureStore(), box = createThreadOutbox({ store, scope: 'scope-refusal', clientId: 'client' });
  const original = base(); await box.persistConfirmedIntent(original, { confirmed: true });
  await box.markTransportStarted({ threadId: original.thread_id, requestId: original.request_id });
  const response = { type: 'thread_ledger.thread.append.v1.error', request_id: original.request_id,
    error_code: 'thread_public_append_stale_lead' };
  for (const bad of [ { code: 'thread_public_append_stale_lead' }, { ...response, request_id: 'other' },
    { ...response, type: 'other.error' }, { type: response.type, request_id: response.request_id, error_code: 'other' } ]) {
    await assert.rejects(box.recordRefusal({ threadId: original.thread_id, requestId: original.request_id, response: bad }), /evidence/);
  }
  assert.equal((await box.readStatus(original.thread_id, original.request_id)).state, 'pending');
  const result = await box.recordRefusal({ threadId: original.thread_id, requestId: original.request_id, response });
  assert.equal(result.state, 'refused_stale_lead');
  await assert.rejects(box.reserveStatusRead({ threadId: original.thread_id, originalRequestId: original.request_id, statusRequestId: 'read' }), /refused/);
  const reopened = createThreadOutbox({ store, scope: 'scope-refusal', clientId: 'client' });
  assert.equal((await reopened.listIntents(original.thread_id))[0].state, 'refused_stale_lead');
});

test('uncertain later evidence blocks a previously authorized retry until a fresh matching status', async () => {
  for (const uncertain of ['conflict', 'unknown']) {
    const store = new FixtureStore(), box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
    const original = base(), args = { threadId: original.thread_id, originalRequestId: original.request_id };
    await box.persistConfirmedIntent(original, { confirmed: true });
    await box.markTransportStarted({ threadId: original.thread_id, requestId: original.request_id });
    await box.reserveStatusRead({ ...args, statusRequestId: 'read-1' });
    await box.recordStatus({ ...args, statusRequestId: 'read-1', response: status('not_delivered') });
    const oldRetry = { ...args, statusRequestId: 'read-1', response: status('not_delivered'), confirmed: true, newRequestId: 'retry' };
    await box.reserveStatusRead({ ...args, statusRequestId: 'read-uncertain' });
    const response = { ...status(uncertain === 'unknown' ? 'unknown' : 'not_delivered'), request_id: 'read-uncertain',
      ...(uncertain === 'conflict' ? { dispatch_id: 'different' } : {}) };
    if (uncertain === 'conflict') await assert.rejects(box.recordStatus({ ...args, statusRequestId: 'read-uncertain', response }), /evidence/);
    else await box.recordStatus({ ...args, statusRequestId: 'read-uncertain', response });
    const reopened = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
    assert.equal((await reopened.readStatus(original.thread_id, original.request_id)).state, 'not_delivered');
    assert.equal((await reopened.readStatus(original.thread_id, original.request_id)).dispatchId, 'fixture-dispatch');
    await assert.rejects(reopened.reserveStatusRead({ ...args, statusRequestId: 'read-uncertain' }), /already used/);
    await assert.rejects(reopened.persistConfirmedRetry(oldRetry), /evidence/);
    const fresh = { ...status('not_delivered'), request_id: 'read-fresh' };
    await reopened.reserveStatusRead({ ...args, statusRequestId: 'read-fresh' });
    await reopened.recordStatus({ ...args, statusRequestId: 'read-fresh', response: fresh });
    assert.equal((await reopened.persistConfirmedRetry({ ...oldRetry, statusRequestId: 'read-fresh', response: fresh })).retry_of, original.request_id);
  }
});

test('scope loss blocks in-flight results even if the confirmed intent committed', async () => {
  const inner = new FixtureStore(); let release, committed;
  const ready = new Promise(resolve => { committed = resolve; });
  const wrapped = { async transact(fn) { const result = await inner.transact(fn); committed(); await new Promise(resolve => { release = resolve; }); return result; } };
  const box = createThreadOutbox({ store: wrapped, scope: 'scope', clientId: 'client' });
  const pending = box.persistConfirmedIntent(base(), { confirmed: true });
  await ready; box.invalidate(); release();
  await assert.rejects(pending, /scope unavailable/);
  const reopened = createThreadOutbox({ store: inner, scope: 'scope', clientId: 'client' });
  assert.deepEqual(await reopened.readIntent(base().thread_id, base().request_id), base());
  await assert.rejects(box.readDraft(base().thread_id), /scope unavailable/);
});

test('unknown status stays pending and concurrent different dispatches cannot both pin', async () => {
  const store = new FixtureStore(), box = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  const original = base(); await box.persistConfirmedIntent(original, { confirmed: true });
  await box.markTransportStarted({ threadId: original.thread_id, requestId: original.request_id });
  const unknown = { ...status('unknown'), request_id: 'read-unknown' };
  const args = { threadId: original.thread_id, originalRequestId: original.request_id };
  await box.reserveStatusRead({ ...args, statusRequestId: 'read-unknown' });
  await box.recordStatus({ ...args, statusRequestId: 'read-unknown', response: unknown });
  assert.deepEqual(await box.readStatus(original.thread_id, original.request_id),
    { state: 'pending', dispatchId: null, lastStatusId: 'read-unknown' });
  await assert.rejects(box.recordStatus({ ...args, statusRequestId: 'read-unknown', response: unknown }), /already used/);
  const reopened = createThreadOutbox({ store, scope: 'scope', clientId: 'client' });
  await assert.rejects(reopened.reserveStatusRead({ ...args, statusRequestId: 'read-unknown' }), /already used/);
  const first = { ...status('admitted'), request_id: 'read-first', dispatch_id: 'dispatch-first' };
  const second = { ...status('admitted'), request_id: 'read-second', dispatch_id: 'dispatch-second' };
  await box.reserveStatusRead({ ...args, statusRequestId: 'read-first' });
  await box.reserveStatusRead({ ...args, statusRequestId: 'read-second' });
  const results = await Promise.allSettled([
    box.recordStatus({ ...args, statusRequestId: 'read-first', response: first }),
    box.recordStatus({ ...args, statusRequestId: 'read-second', response: second }),
  ]);
  assert.equal(results.filter(item => item.status === 'fulfilled').length, 1);
  assert.equal(results.filter(item => item.status === 'rejected').length, 1);
  assert.equal((await box.readStatus(original.thread_id, original.request_id)).dispatchId, 'dispatch-first');
});
