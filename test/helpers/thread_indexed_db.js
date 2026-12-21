'use strict';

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

module.exports = { fakeIndexedDB };
