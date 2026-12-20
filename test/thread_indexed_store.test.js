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
