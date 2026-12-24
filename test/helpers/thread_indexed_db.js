'use strict';

// An event-driven IndexedDB stub. These tests do not establish browser IDB
// behavior; a real-browser persistence/rollback check remains required.
// As in a browser, transactions on the store take turns: one that began before
// another's commit must not write its older copy back over it.
function fakeIndexedDB() {
  const data = new Map(), turns = [];
  return { open() {
    const open = {};
    setImmediate(() => {
      let closed = false;
      const db = {
        objectStoreNames: { contains: () => true }, createObjectStore() {},
        close() { closed = true; },
        transaction() {
          if (closed) throw new Error('closed');
          let pending = 0, finished = false, copy = null;
          const waiting = [];
          const begin = () => {
            copy = new Map([...data].map(([key, value]) => [key, structuredClone(value)]));
            for (const start of waiting.splice(0)) start();
            complete();
          };
          const finish = () => {
            finished = true;
            const first = turns[0] === begin;
            turns.splice(turns.indexOf(begin), 1);
            if (first) turns[0]?.();
          };
          const tx = { abort() { if (!finished) { finish(); setImmediate(() => tx.onabort?.()); } },
            objectStore() { return {
              get(key) { return request(() => copy.get(key)); },
              put(value, key) { return request(() => { copy.set(key, structuredClone(value)); return key; }); },
            }; } };
          function complete() {
            setImmediate(() => {
              if (finished || pending) return;
              data.clear(); for (const [key, value] of copy) data.set(key, value);
              finish(); tx.oncomplete?.();
            });
          }
          function request(work) {
            const result = {}; pending++;
            const start = () => setImmediate(() => {
              if (finished) return;
              result.result = work(); result.onsuccess?.(); pending--; complete();
            });
            if (copy) start(); else waiting.push(start);
            return result;
          }
          turns.push(begin);
          if (turns[0] === begin) begin();
          return tx;
        },
      };
      open.result = db; open.onupgradeneeded?.(); open.onsuccess?.();
    });
    return open;
  } };
}

module.exports = { fakeIndexedDB };
