'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { openThreadIndexedStore } = require('../renderer/next/thread_indexed_store');
const { createThreadOutbox } = require('../renderer/next/thread_outbox');

// An event-driven IndexedDB stub. These tests do not establish browser IDB
// behavior; a real-browser persistence/rollback check remains required.
function fakeIndexedDB() {
  const data = new Map();
  return { open() {
    const open = {};
    setImmediate(() => {
      let closed = false;
      const db = {
        objectStoreNames: { contains: () => true }, createObjectStore() {},
        close() { closed = true; },
        transaction() {
          if (closed) throw new Error('closed');
          let pending = 0, finished = false;
          const copy = new Map([...data].map(([key, value]) => [key, structuredClone(value)]));
          const tx = { abort() { if (!finished) { finished = true; setImmediate(() => tx.onabort?.()); } },
            objectStore() { return {
              get(key) { return request(() => copy.get(key)); },
              put(value, key) { return request(() => { copy.set(key, structuredClone(value)); return key; }); },
            }; } };
          function complete() {
            setImmediate(() => {
              if (finished || pending) return;
              finished = true; data.clear(); for (const [key, value] of copy) data.set(key, value);
              tx.oncomplete?.();
            });
          }
          function request(work) {
            const result = {}; pending++;
            setImmediate(() => {
              if (finished) return;
              result.result = work(); result.onsuccess?.(); pending--; complete();
            });
            return result;
          }
          complete(); return tx;
        },
      };
      open.result = db; open.onupgradeneeded?.(); open.onsuccess?.();
    });
    return open;
  } };
}

test('requires explicit IndexedDB and database name, with no fallback', async () => {
  await assert.rejects(openThreadIndexedStore(), /required/);
  await assert.rejects(openThreadIndexedStore({ indexedDB: fakeIndexedDB(), name: '' }), /required/);
});

test('stub transaction resolves after commit and rolls back when work fails', async () => {
  const store = await openThreadIndexedStore({ indexedDB: fakeIndexedDB(), name: 'fixture' });
  await store.transact(async tx => { await tx.put('a', 'committed'); });
  assert.equal(await store.transact(tx => tx.get('a')), 'committed');
  await assert.rejects(store.transact(async tx => { await tx.put('a', 'not committed'); throw new Error('stop'); }), /stop/);
  assert.equal(await store.transact(tx => tx.get('a')), 'committed');
  store.close(); await assert.rejects(store.transact(() => {}), /unavailable/);
});

test('stub-backed outbox retains separate draft and confirmed intent after reopen', async () => {
  const indexedDB = fakeIndexedDB();
  let store = await openThreadIndexedStore({ indexedDB, name: 'fixture' });
  let box = createThreadOutbox({ store, scope: 'opaque', clientId: 'profile' });
  const intent = { thread_id: 'thread-a', request_id: 'request-a', input: 'text\nexact',
    expected_lead: { stream_id: 'fixture:lead', generation: 'g' } };
  await box.saveDraft('thread-a', 'private draft');
  await box.persistConfirmedIntent(intent, { confirmed: true });
  box.invalidate(); store.close();
  store = await openThreadIndexedStore({ indexedDB, name: 'fixture' });
  box = createThreadOutbox({ store, scope: 'opaque', clientId: 'profile' });
  assert.equal(await box.readDraft('thread-a'), 'private draft');
  assert.deepEqual(await box.readIntent('thread-a', 'request-a'), intent);
  assert.equal(await box.readDraft('thread-b'), null);
  store.close();
});

test('V2 consumes its draft atomically and preserves the scoped ID, input and terminal receipt after reopen', async () => {
  const indexedDB = fakeIndexedDB();
  let store = await openThreadIndexedStore({ indexedDB, name: 'records' });
  const box = scope => createThreadOutbox({ store, scope, clientId: 'profile' });
  const first = box('a'), intent = { type: 'thread_ledger.thread.append.v2', thread_id: 't',
    request_id: 'one', input: '  first\nsecond  ' };
  const version = await first.saveDraft('t', intent.input);
  await assert.rejects(first.records.persist({ ...intent, input: 'different' }, version), /does not match/);
  assert.deepEqual(await first.records.list('t'), []);
  assert.equal(await first.readDraft('t'), intent.input);
  await first.records.persist(intent, version);
  assert.equal(await first.readDraft('t'), '');
  await first.saveDraft('t', 'newer text');
  await assert.rejects(first.records.start({ ...intent, input: 'changed' }), /unavailable/);
  await assert.rejects(first.records.start({ ...intent, thread_id: 'other' }), /Invalid/);
  await first.records.start(intent);
  store.close();
  store = await openThreadIndexedStore({ indexedDB, name: 'records' });
  const next = box('a');
  assert.deepEqual(await box('b').records.list('t'), []);
  assert.deepEqual(await next.records.list('other'), []);
  assert.deepEqual(await next.records.list('t'), [{ intent, state: 'unknown', dispatchId: null }]);
  assert.deepEqual(await next.listIntents('t'), []);
  assert.equal(await next.readDraft('t'), 'newer text');
  await assert.rejects(next.records.start(intent), /unavailable/);
  const ack = { type: intent.type + '.ok', thread_id: 't', request_id: 'one', dispatch_id: 'route', state: 'saved' };
  await next.records.accept(intent, ack);
  await next.records.accept(intent, { ...ack, state: 'answered', dispatch_id: 'wrong' });
  assert.equal((await next.records.list('t'))[0].state, 'saved');
  await next.records.accept(intent, { ...ack, state: 'answered' });
  await next.records.accept(intent, ack);
  await assert.rejects(next.records.start(intent), /unavailable/);
  store.close();
  store = await openThreadIndexedStore({ indexedDB, name: 'records' });
  assert.deepEqual(await box('a').records.list('t'), [{ intent, state: 'answered', dispatchId: 'route' }]);
  store.close();
});
