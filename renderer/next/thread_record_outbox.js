'use strict';
const { threadMedia, threadRecordAppend, decodeThreadRecord } = require('../../pentacle-chat-core/src/services/threadRecord.ts');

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
    const happenedAt = typeof row.happenedAt === 'string' && Number.isFinite(Date.parse(row.happenedAt)) ? row.happenedAt : null;
    return { intent: Object.freeze(intent), state: row.state, dispatchId: row.dispatchId,
      ...(row.state === 'draft' && row.conflict === true && { conflict: true }),
      ...(row.resubmitted === true && { resubmitted: true }),
      ...(happenedAt && { happenedAt }), ...(row.destinationThreadId && {destinationThreadId: row.destinationThreadId}) };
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
    const happenedAt = new Date(Date.now()).toISOString();
    return transaction(async tx => {
      const ids = await index(tx, intent.thread_id);
      if (ids.includes(intent.request_id)) {
        const prior = await read(tx, intent.thread_id, intent.request_id);
        if (prior?.state !== 'draft' || prior.intent.input !== intent.input
            || JSON.stringify(threadMedia(prior.intent)) !== JSON.stringify(threadMedia(intent))) throw new Error('Draft changed');
        await consumeDraft(tx, intent, draftVersion);
        await tx.put(rowKey(intent.request_id), {intent, state: 'not_submitted', dispatchId: null, happenedAt: prior.happenedAt || happenedAt,
          ...(prior.resubmitted && { resubmitted: true })});
        return intent;
      }
      if (await tx.get(rowKey(intent.request_id)) != null
        || await tx.get(key('request', intent.request_id)) != null) throw new Error('Thread record already exists');
      // A recording has its own identity and never consumes a newer typed draft.
      if (!intent.voice || draftVersion !== undefined) await consumeDraft(tx, intent, draftVersion);
      await tx.put(rowKey(intent.request_id), { intent, state: 'not_submitted', dispatchId: null, happenedAt });
      await tx.put(indexKey(intent.thread_id), [...ids, intent.request_id]);
      return intent;
    });
  }
  // Claim once across tabs. Recovery uses only this persisted V2 frame.
  function start(intent) {
    return transaction(async tx => {
      const prior = await read(tx, intent.thread_id, intent.request_id);
      if (prior?.state !== 'not_submitted' || prior.intent.input !== intent.input
        || JSON.stringify(threadMedia(prior.intent)) !== JSON.stringify(threadMedia(intent))
        || JSON.stringify(prior.intent.closed_decision) !== JSON.stringify(intent.closed_decision)) throw new Error('Thread retry unavailable');
      await tx.put(rowKey(intent.request_id), { ...prior, state: 'unknown' });
      return prior.intent;
    });
  }
  // Claim a request that saved nothing with the thread's current decision. A
  // conflict permits this once for the life of the request, so the row keeps
  // the mark. The draft may already hold newer words.
  function reclaim(intent, decision) {
    return transaction(async tx => {
      const prior = await read(tx, intent.thread_id, intent.request_id);
      if (!(prior?.state === 'not_submitted' || (prior?.state === 'draft' && prior.conflict))
        || JSON.stringify(prior.intent) !== JSON.stringify(intent)) throw new Error('Thread retry unavailable');
      const { conflict, ...row } = prior, { closed_decision, ...message } = prior.intent;
      const next = Object.freeze(threadRecordAppend({ ...message, ...(decision && { closed_decision: decision }) }));
      await tx.put(rowKey(intent.request_id), { ...row, intent: next, state: 'unknown', ...(conflict && { resubmitted: true }) });
      return next;
    });
  }
  // The caller has proven that this request was not saved and never will be.
  // Without a conflict mark only an explicit Send submits it again.
  function restoreUnsaved(intent) {
    return transaction(async tx => {
      const prior = await read(tx, intent.thread_id, intent.request_id);
      if (prior?.state !== 'unknown' || JSON.stringify(prior.intent) !== JSON.stringify(intent)) return prior;
      const next = { ...prior, state: 'draft' };
      await tx.put(rowKey(intent.request_id), next);
      return next;
    });
  }
  function discard(thread, id) {
    return transaction(async tx => {
      const row = await read(tx, thread, id);
      if (row?.state !== 'not_submitted') throw new Error('Thread discard unavailable');
      const ids = await index(tx, thread);
      await tx.put(indexKey(thread), ids.filter(value => value !== id));
      await tx.put(rowKey(id), null);
    });
  }
  function accept(request, response, { replay = false } = {}) {
    return transaction(async tx => {
      const id = request.original_request_id ?? request.request_id;
      const prior = await read(tx, request.thread_id, id);
      if (!prior || prior.state === 'not_submitted') throw new Error('Thread record unavailable');
      if (!['unknown', 'saved'].includes(prior.state)) return prior;
      // A replay can fail validation after the original has already been saved.
      // A refusal of an earlier copy says nothing about the present claim.
      const refused = !replay && JSON.stringify(request.closed_decision) === JSON.stringify(prior.intent.closed_decision)
        && request.type === prior.intent.type && response?.type === request.type + '.error'
        && response.thread_id === request.thread_id && response.request_id === id && response.refused === true;
      const result = decodeThreadRecord(response, request, prior.dispatchId ?? undefined, prior.intent.closed_decision);
      let next;
      if (refused && prior.state === 'unknown') next = { ...prior, state: 'draft', ...(response.conflict === true && !prior.resubmitted && { conflict: true }) };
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
  return { persist, list, start, reclaim, restoreUnsaved, discard, accept, confirmPending };
}
module.exports = { createThreadRecordOutbox };
