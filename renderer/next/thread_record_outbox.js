'use strict';
const { threadRecordAppend, decodeThreadRecord } = require('../../pentacle-chat-core/src/services/threadRecord.ts');

// Keep the V1 index readable by old clients. Both versions consume drafts
// atomically in the same profile, but only this index owns thread records.
function createThreadRecordOutbox({ key, check, store, consumeDraft }) {
  const rowKey = id => key('v2-request', id);
  const indexKey = thread => key('v2-requests', thread);
  async function transaction(work) {
    check();
    const result = await store.transact(async tx => {
      check(); const value = await work(tx); check(); return value;
    });
    check(); return result;
  }
  async function read(tx, thread, id) {
    const row = await tx.get(rowKey(id));
    if (row == null) return null;
    const intent = threadRecordAppend(row.intent);
    const sent = ['saved', 'answered', 'dropped'].includes(row.state);
    if (row.intent.type !== intent.type || intent.thread_id !== thread || intent.request_id !== id
      || (!sent && !['not_submitted', 'unknown', 'draft'].includes(row.state))
      || (sent ? typeof row.dispatchId !== 'string' || !row.dispatchId.trim() : row.dispatchId !== null)) {
      throw new Error('Invalid stored thread record');
    }
    return { intent: Object.freeze(intent), state: row.state, dispatchId: row.dispatchId,
      ...(row.destinationThreadId && {destinationThreadId: row.destinationThreadId}) };
  }
  async function index(tx, thread) {
    const ids = await tx.get(indexKey(thread)) ?? [];
    if (!Array.isArray(ids) || new Set(ids).size !== ids.length || ids.some(id => typeof id !== 'string' || !id.trim())) {
      throw new Error('Invalid thread record index');
    }
    return ids;
  }
  function list(thread) {
    return transaction(async tx => {
      const rows = [];
      for (const id of await index(tx, thread)) {
        const row = await read(tx, thread, id);
        if (!row) throw new Error('Missing stored thread record');
        rows.push(row);
      }
      return rows;
    });
  }
  function persist(source, draftVersion) {
    const intent = Object.freeze(threadRecordAppend(source));
    return transaction(async tx => {
      const ids = await index(tx, intent.thread_id);
      if (ids.includes(intent.request_id)) {
        const prior = await read(tx, intent.thread_id, intent.request_id);
        if (prior?.state !== 'draft' || prior.intent.input !== intent.input) throw new Error('Draft changed');
        await consumeDraft(tx, intent, draftVersion);
        await tx.put(rowKey(intent.request_id), {intent, state: 'not_submitted', dispatchId: null});
        return intent;
      }
      if (await tx.get(rowKey(intent.request_id)) != null
        || await tx.get(key('request', intent.request_id)) != null) throw new Error('Thread record already exists');
      await consumeDraft(tx, intent, draftVersion);
      await tx.put(rowKey(intent.request_id), { intent, state: 'not_submitted', dispatchId: null });
      await tx.put(indexKey(intent.thread_id), [...ids, intent.request_id]);
      return intent;
    });
  }
  // Claim once across tabs. A crash after this commit is ambiguous. All
  // subsequent operations on the original ID must be reads.
  function start(intent) {
    return transaction(async tx => {
      const prior = await read(tx, intent.thread_id, intent.request_id);
      if (prior?.state !== 'not_submitted' || prior.intent.input !== intent.input
        || JSON.stringify(prior.intent.closed_decision) !== JSON.stringify(intent.closed_decision)) throw new Error('Thread retry unavailable');
      await tx.put(rowKey(intent.request_id), { ...prior, state: 'unknown' });
      return prior.intent;
    });
  }
  function accept(request, response) {
    return transaction(async tx => {
      const id = request.original_request_id ?? request.request_id;
      const prior = await read(tx, request.thread_id, id);
      if (!prior || prior.state === 'not_submitted') throw new Error('Thread record unavailable');
      if (!['unknown', 'saved'].includes(prior.state)) return prior;
      const refused = request.type === prior.intent.type && response?.type === request.type + '.error'
        && response.thread_id === request.thread_id && response.request_id === id && response.refused === true;
      const result = decodeThreadRecord(response, request, prior.dispatchId ?? undefined, prior.intent.closed_decision);
      let next;
      if (refused && prior.state === 'unknown') next = { ...prior, state: 'draft' };
      else if (result && result.state !== 'unknown') {
        if (prior.destinationThreadId && prior.destinationThreadId !== result.destination_thread_id) return prior;
        next = { ...prior, state: result.state, dispatchId: result.dispatch_id,
          ...(result.destination_thread_id && {destinationThreadId: result.destination_thread_id}) };
      }
      else return prior;
      await tx.put(rowKey(id), next);
      return next;
    });
  }
  // A validated pending page is positive receipt evidence, including when
  // the append acknowledgment and the independent status reply were lost.
  function confirmPending(thread, matches) {
    return transaction(async tx => {
      for (const [id, dispatchId] of matches) {
        const prior = await read(tx, thread, id);
        if (prior?.state !== 'unknown' || prior.intent.closed_decision) continue;
        await tx.put(rowKey(id), { ...prior, state: 'saved', dispatchId });
      }
    });
  }
  return { persist, list, start, accept, confirmPending };
}
module.exports = { createThreadRecordOutbox };
