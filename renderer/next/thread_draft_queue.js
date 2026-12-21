'use strict';

// Serializes an originating profile's drafts across unmounts. Failed text is
// retained in memory under its exact namespace/thread until saved or reload;
// it is never exposed to a different namespace.
const queues = new Map();
function createThreadDraftQueue({ namespace, outbox } = {}) {
  if (typeof namespace !== 'string' || !namespace || !outbox) throw new TypeError('Draft queue dependencies required');
  let threads = queues.get(namespace);
  if (!threads) { threads = new Map(); queues.set(namespace, threads); }
  const own = new Set();
  function item(threadId) {
    if (typeof threadId !== 'string' || !threadId) throw new TypeError('Thread ID required');
    let value = threads.get(threadId);
    if (!value) { value = { tail: Promise.resolve(), sequence: 0, text: null, failed: false }; threads.set(threadId, value); }
    return value;
  }
  function save(threadId, text, resumeId) {
    if (typeof text !== 'string') throw new TypeError('Draft text required');
    const value = item(threadId), sequence = ++value.sequence; value.text = text;
    const work = value.tail.catch(() => {}).then(() => outbox.saveDraft(threadId, text, resumeId));
    value.tail = work; own.add(work);
    work.then(() => { if (value.sequence === sequence) { value.failed = false; value.text = null; } },
      () => { if (value.sequence === sequence) value.failed = true; }).finally(() => own.delete(work));
    return work;
  }
  async function load(threadId, readOutbox) {
    const value = item(threadId);
    for (;;) {
      const observed = value.tail;
      try { await observed; } catch (_) {}
      // A scoped read must still revalidate authorization even when a failed
      // write left a recoverable in-memory edit.
      const persisted = await readOutbox.readDraftSnapshot(threadId);
      if (observed !== value.tail) continue;
      if (value.failed) return { text: value.text, version: 0, failed: true };
      return { ...persisted, failed: false };
    }
  }
  async function close() { await Promise.allSettled([...own]); outbox.invalidate(); }
  return { save, load, close };
}
module.exports = { createThreadDraftQueue };
