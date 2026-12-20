'use strict';

// Browser-local transaction adapter. Construct only after a verified scope is
// available; the database name or origin never grants access by itself.
function openThreadIndexedStore({ indexedDB, name } = {}) {
  if (!indexedDB || typeof indexedDB.open !== 'function' || typeof name !== 'string' || !name) {
    return Promise.reject(new TypeError('IndexedDB and an explicit store name are required'));
  }
  return new Promise((resolve, reject) => {
    let settled = false;
    const request = indexedDB.open(name, 1);
    request.onupgradeneeded = () => {
      const db = request.result;
      if (!db.objectStoreNames.contains('records')) db.createObjectStore('records');
    };
    request.onerror = () => { if (!settled) { settled = true; reject(request.error || new Error('Thread store unavailable')); } };
    request.onblocked = () => { if (!settled) { settled = true; reject(new Error('Thread store blocked')); } };
    request.onsuccess = () => {
      const db = request.result;
      if (settled) { db.close(); return; }
      settled = true;
      let closed = false;
      const close = () => { if (!closed) { closed = true; db.close(); } };
      db.onversionchange = close;
      function transact(work) {
        if (closed || typeof work !== 'function') return Promise.reject(new Error('Thread store unavailable'));
        return new Promise((resolveTransaction, rejectTransaction) => {
          let tx;
          try { tx = db.transaction('records', 'readwrite'); }
          catch (error) { rejectTransaction(error); return; }
          let completedWork = false, result, cause = null;
          const objectStore = tx.objectStore('records');
          const requestResult = operation => new Promise((resolveRequest, rejectRequest) => {
            operation.onsuccess = () => resolveRequest(operation.result);
            operation.onerror = () => rejectRequest(operation.error || new Error('Thread store request failed'));
          });
          const adapter = {
            get(key) { return requestResult(objectStore.get(key)); },
            put(key, value) { return requestResult(objectStore.put(value, key)); },
          };
          tx.oncomplete = () => completedWork ? resolveTransaction(result)
            : rejectTransaction(new Error('Thread transaction completed before its work'));
          tx.onabort = () => rejectTransaction(cause || tx.error || new Error('Thread transaction aborted'));
          tx.onerror = () => {}; // The abort event carries the final outcome.
          Promise.resolve().then(() => work(adapter)).then(value => {
            result = value; completedWork = true;
          }, error => {
            cause = error;
            try { tx.abort(); } catch { rejectTransaction(error); }
          });
        });
      }
      resolve({ transact, close });
    };
  });
}
module.exports = { openThreadIndexedStore };
