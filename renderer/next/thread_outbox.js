'use strict';
const { threadMedia } = require('../../pentacle-chat-core/src/services/threadRecord.ts');

// Fixture-ready local outbox. The owner injects a freshly verified, non-secret
// scope and browser-profile client ID; neither grants authority. The store must
// atomically commit a transaction before resolving and roll it back on throw.
// No origin default, implicit storage, transport, or automatic send exists here.
const { decodeThreadAppend, decodeThreadAppendStatus } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const { createThreadRecordOutbox } = require('./thread_record_outbox');
const present = value => typeof value === 'string' && value.trim().length > 0;
function createThreadOutbox({ store, scope, clientId } = {}) {
  if (!store || typeof store.transact !== 'function' || !present(scope) || !present(clientId)) {
    throw new TypeError('Verified scope, client and transactional store are required');
  }
  let active = true;
  const check = () => { if (!active) throw new Error('Thread scope unavailable'); };
  const key = (...parts) => JSON.stringify(['thread-outbox-v1', scope, clientId, ...parts]);
  const threadKey = threadId => {
    if (!present(threadId)) throw new TypeError('Thread ID is required');
    return threadId;
  };
  const snapshot = source => {
    if (!source || !present(source.thread_id) || !present(source.request_id)
      || typeof source.input !== 'string' || !source.input.trim()
      || !source.expected_lead || !present(source.expected_lead.stream_id)
      || !present(source.expected_lead.generation)
      || (Object.hasOwn(source, 'retry_of') && (!present(source.retry_of) || source.retry_of === source.request_id))) {
      throw new TypeError('Invalid thread intent');
    }
    return { thread_id: source.thread_id, request_id: source.request_id, input: source.input,
      expected_lead: { stream_id: source.expected_lead.stream_id, generation: source.expected_lead.generation },
      ...(Object.hasOwn(source, 'retry_of') ? { retry_of: source.retry_of } : {}) };
  };
  const freeze = value => Object.freeze({ ...value, expected_lead: Object.freeze({ ...value.expected_lead }) });
  const readRecord = async (tx, requestId) => {
    const value = await tx.get(key('request', requestId)); check();
    if (value == null) return null;
    const validStates = ['pending', 'admitted', 'delivered', 'answered', 'failed_after_delivery', 'not_delivered', 'refused_stale_lead'];
    if (!value || typeof value !== 'object' || !value.intent || !validStates.includes(value.state)
      || (value.dispatch_id !== null && !present(value.dispatch_id))
      || (!['pending', 'refused_stale_lead'].includes(value.state) && !present(value.dispatch_id))
      || (value.state === 'refused_stale_lead' && value.dispatch_id !== null)
      || (value.last_status_id !== null && !present(value.last_status_id))
      || typeof value.status_uncertain !== 'boolean') throw new Error('Stored thread intent is invalid');
    // Records from before the marker existed are ambiguous, never replayable.
    return { ...value, dispatch_started: value.dispatch_started !== false, intent: snapshot(value.intent) };
  };
  async function readDraftSnapshot(threadId) {
    check(); const id = threadKey(threadId);
    const value = await store.transact(async tx => { check(); return await tx.get(key('draft', id)); });
    check();
    if (value == null) return { text: null, version: 0 };
    if (!value || typeof value.text !== 'string' || !Number.isSafeInteger(value.version) || value.version < 1) throw new Error('Stored thread draft is invalid');
    return { text: value.text, version: value.version, ...threadMedia({ attachments: value.attachments }), ...(value.resumeId && {resumeId: value.resumeId}) };
  }
  async function readDraft(threadId) { return (await readDraftSnapshot(threadId)).text; }
  async function saveDraft(threadId, text, resumeId, images) {
    check(); const id = threadKey(threadId);
    if (typeof text !== 'string') throw new TypeError('Draft text must be a string');
    const result = await store.transact(async tx => {
      check(); const previous = await tx.get(key('draft', id)); check();
      if (previous != null && (typeof previous.text !== 'string' || !Number.isSafeInteger(previous.version) || previous.version < 1)) throw new Error('Stored thread draft is invalid');
      const version = (previous?.version || 0) + 1;
      if (!Number.isSafeInteger(version)) throw new Error('Thread draft version exhausted');
      await tx.put(key('draft', id), { text, version,
        ...(images?.length && threadMedia({ attachments: images })), ...(resumeId && {resumeId}) }); check(); return version;
    });
    check(); return result;
  }
  async function consumeDraft(tx, intent, draftVersion) {
    if (!Number.isSafeInteger(draftVersion) || draftVersion < 1) throw new TypeError('Invalid draft version');
    const draftKey = key('draft', intent.thread_id), current = await tx.get(draftKey); check();
    if (current != null && (typeof current.text !== 'string' || !Number.isSafeInteger(current.version) || current.version < 1)) throw new Error('Stored thread draft is invalid');
    if (!current || current.version < draftVersion) throw new Error('Thread draft version unavailable');
    // A newer edit can already exist. Claim the exact submitted revision
    // inside the intent transaction so a stale tab cannot send it again.
    const claim = key('draft-claim', intent.thread_id, draftVersion);
    const requestId = await tx.get(claim);
    if (requestId) throw Object.assign(new Error('Draft already sent'), { code: 'draft_claimed', requestId });
    await tx.put(claim, intent.request_id);
    if (current.version === draftVersion) {
      if (current.text !== intent.input) throw new Error('Thread draft does not match intent');
      if (!Number.isSafeInteger(current.version + 1)) throw new Error('Thread draft version exhausted');
      await tx.put(draftKey, { text: '', version: current.version + 1 }); check();
    }
  }
  const records = createThreadRecordOutbox({ key, check, store, consumeDraft });
  async function persistConfirmedIntent(source, { confirmed = false, requireNew = false, draftVersion } = {}) {
    check();
    if (confirmed !== true) throw new TypeError('Explicit Send is required');
    if (draftVersion !== undefined && (!Number.isSafeInteger(draftVersion) || draftVersion < 1)) throw new TypeError('Invalid draft version');
    if (source && Object.hasOwn(source, 'retry_of')) throw new TypeError('Use the explicit retry operation');
    const intent = snapshot(source), indexKey = key('request', intent.request_id);
    await store.transact(async tx => {
      check(); const prior = await readRecord(tx, intent.request_id);
      if (prior) {
        if (JSON.stringify(prior.intent) !== JSON.stringify(intent)) throw new Error('Thread intent conflict');
        if (requireNew) throw new Error('Thread intent already exists');
        return;
      }
      const threadIndexKey = key('thread-requests', intent.thread_id);
      const requests = await tx.get(threadIndexKey); check();
      if (requests != null && (!Array.isArray(requests) || requests.some(id => !present(id)))) throw new Error('Thread request index is invalid');
      if (draftVersion !== undefined) await consumeDraft(tx, intent, draftVersion);
      await tx.put(indexKey, { intent, dispatch_id: null, state: 'pending', last_status_id: null, status_uncertain: false, dispatch_started: false }); check();
      await tx.put(threadIndexKey, [...(requests || []), intent.request_id]); check();
    });
    check(); return freeze(intent);
  }
  async function readIntent(threadId, requestId) {
    check(); const id = threadKey(threadId);
    if (!present(requestId)) throw new TypeError('Request ID is required');
    const value = await store.transact(async tx => { check(); return await readRecord(tx, requestId); });
    check();
    if (!value || value.intent.thread_id !== id) return null;
    return freeze(value.intent);
  }
  // Discovery is limited to this injected scope, client and thread; it never sends.
  async function listIntents(threadId) {
    check(); const id = threadKey(threadId);
    const records = await store.transact(async tx => {
      check(); const requests = await tx.get(key('thread-requests', id)); check();
      if (requests == null) return [];
      if (!Array.isArray(requests) || requests.some(requestId => !present(requestId)) || new Set(requests).size !== requests.length) throw new Error('Thread request index is invalid');
      const values = [];
      for (const requestId of requests) {
        const value = await readRecord(tx, requestId);
        if (!value || value.intent.thread_id !== id || value.intent.request_id !== requestId) throw new Error('Thread request index is inconsistent');
        values.push(value);
      }
      return values;
    });
    check(); return records.map(value => ({ intent: freeze(value.intent), state: value.state, dispatchId: value.dispatch_id, started: value.dispatch_started }));
  }
  async function markTransportStarted({ threadId, requestId, draftVersion } = {}) {
    check(); threadKey(threadId);
    if (!present(requestId) || (draftVersion !== undefined && (!Number.isSafeInteger(draftVersion) || draftVersion < 1))) throw new TypeError('Thread intent unavailable');
    const saved = await store.transact(async tx => {
      check(); const prior = await readRecord(tx, requestId);
      if (!prior || prior.intent.thread_id !== threadId || prior.state !== 'pending' || prior.dispatch_started) throw new Error('Thread intent is not unstarted');
      if (prior.intent.retry_of) {
        // Another tab may have confirmed the same non-delivery with a new read ID.
        // Recheck the claimed successor and both pieces of evidence atomically.
        const predecessor = prior.intent.retry_of, proof = prior.retry_proof;
        const original = await readRecord(tx, predecessor);
        const claim = await tx.get(key('successor', predecessor)); check();
        if (claim !== requestId || !original || original.state !== 'not_delivered' || original.status_uncertain
          || original.intent.thread_id !== threadId || original.intent.request_id !== predecessor
          || prior.intent.request_id !== requestId || original.intent.input !== prior.intent.input
          || original.intent.expected_lead.stream_id !== prior.intent.expected_lead.stream_id
          || original.intent.expected_lead.generation !== prior.intent.expected_lead.generation
          || !proof?.confirmed || proof.dispatchId !== original.dispatch_id
          || acceptedStatus(proof.response, threadId, proof.statusRequestId, predecessor, original.dispatch_id)?.state !== 'not_delivered') {
          throw new Error('Retry evidence unavailable');
        }
        const latest = await tx.get(key('status-read', original.last_status_id)); check();
        if (latest?.state !== 'consumed' || latest.thread_id !== threadId || latest.request_id !== predecessor) {
          throw new Error('Retry evidence unavailable');
        }
      }
      if (draftVersion !== undefined) {
        const draftKey = key('draft', threadId), draft = await tx.get(draftKey); check();
        if (!draft || !Number.isSafeInteger(draft.version) || draft.version < draftVersion || typeof draft.text !== 'string') throw new Error('Thread draft version unavailable');
        if (draft.version === draftVersion) {
          if (draft.text !== prior.intent.input || !Number.isSafeInteger(draft.version + 1)) throw new Error('Thread draft does not match intent');
          await tx.put(draftKey, { text: '', version: draft.version + 1 }); check();
        }
      }
      await tx.put(key('request', requestId), { ...prior, dispatch_started: true }); check(); return prior.intent;
    });
    check(); return freeze(saved);
  }
  async function readUnstarted(threadId, requestId) {
    check(); threadKey(threadId);
    const value = await store.transact(async tx => { check(); return await readRecord(tx, requestId); }); check();
    if (!value || value.intent.thread_id !== threadId || value.state !== 'pending' || value.dispatch_started) return null;
    return { intent: freeze(value.intent), retryEvidence: value.retry_proof || null };
  }
  async function readStatus(threadId, requestId) {
    check(); const id = threadKey(threadId);
    if (!present(requestId)) throw new TypeError('Request ID is required');
    const value = await store.transact(async tx => { check(); return await readRecord(tx, requestId); });
    check();
    if (!value || value.intent.thread_id !== id) return null;
    return { state: value.state, dispatchId: value.dispatch_id, lastStatusId: value.last_status_id };
  }
  // Reserve locally before a pure status lookup so a correlation ID cannot be
  // reused after reload. This is not a server reservation or send authority.
  async function reserveStatusRead({ threadId, originalRequestId, statusRequestId } = {}) {
    check(); threadKey(threadId);
    if (!present(originalRequestId) || !present(statusRequestId) || originalRequestId === statusRequestId) {
      throw new TypeError('A new status request ID is required');
    }
    await store.transact(async tx => {
      check(); const prior = await readRecord(tx, originalRequestId);
      if (!prior || prior.intent.thread_id !== threadId) throw new Error('Thread status unavailable');
      if (prior.state === 'refused_stale_lead') throw new Error('Thread input was refused before admission');
      if (!prior.dispatch_started) throw new Error('Thread input has not started');
      const readKey = key('status-read', statusRequestId), existing = await tx.get(readKey); check();
      if (existing != null) throw new Error('Status request ID already used');
      await tx.put(readKey, { thread_id: threadId, request_id: originalRequestId, state: 'reserved' }); check();
    });
    check(); return Object.freeze({ thread_id: threadId, original_request_id: originalRequestId, request_id: statusRequestId });
  }
  function acceptedStatus(response, threadId, statusRequestId, originalRequestId, expectedDispatchId) {
    // The shared decoder will also enforce the optional dispatch pin after its
    // reviewed handoff. Retain this fail-closed check at the atomic write seam.
    const decoded = decodeThreadAppendStatus(response, threadId, statusRequestId, originalRequestId,
      expectedDispatchId || undefined);
    if (!decoded) return null;
    if (decoded.state === 'unknown') return decoded.dispatch_id === undefined ? decoded : null;
    if (!present(decoded.dispatch_id) || (expectedDispatchId && decoded.dispatch_id !== expectedDispatchId)) return null;
    return decoded;
  }
  function advance(current, incoming) {
    if (incoming === 'unknown') return current;
    const terminal = new Set(['answered', 'failed_after_delivery', 'not_delivered']);
    if (terminal.has(current)) {
      if ((current === 'not_delivered' || terminal.has(incoming)) && current !== incoming) throw new Error('Conflicting thread status');
      return current;
    }
    if (current === 'delivered' && incoming === 'not_delivered') throw new Error('Conflicting thread status');
    if (current === 'delivered' && incoming === 'admitted') return current;
    return incoming;
  }
  async function recordAppend({ threadId, requestId, response } = {}) {
    check(); threadKey(threadId);
    if (!present(requestId)) throw new TypeError('Request ID is required');
    const result = await store.transact(async tx => {
      check(); const prior = await readRecord(tx, requestId);
      if (!prior || prior.intent.thread_id !== threadId) throw new Error('Thread append unavailable');
      if (prior.state === 'refused_stale_lead') throw new Error('Thread input was refused before admission');
      if (!prior.dispatch_started) throw new Error('Thread input has not started');
      const decoded = decodeThreadAppend(response, threadId, requestId, prior.dispatch_id || undefined);
      if (!decoded || (decoded.state === 'unknown' ? decoded.dispatch_id !== undefined
        : !present(decoded.dispatch_id) || (prior.dispatch_id && decoded.dispatch_id !== prior.dispatch_id))) {
        await tx.put(key('request', requestId), { ...prior, status_uncertain: true }); check();
        return { invalid: true };
      }
      let nextState;
      try { nextState = advance(prior.state, decoded.state); } catch (_) { nextState = null; }
      if (nextState === null) {
        await tx.put(key('request', requestId), { ...prior, status_uncertain: true }); check();
        return { invalid: true };
      }
      const next = { ...prior, state: nextState, dispatch_id: prior.dispatch_id || decoded.dispatch_id || null,
        status_uncertain: decoded.state === 'unknown' ? true : prior.status_uncertain };
      await tx.put(key('request', requestId), next); check();
      return { state: next.state, dispatchId: next.dispatch_id, lastStatusId: next.last_status_id };
    });
    check();
    if (result.invalid) throw new Error('Thread append evidence unavailable or conflicting');
    return result;
  }
  async function recordRefusal({ threadId, requestId, response } = {}) {
    check(); threadKey(threadId);
    if (!present(requestId) || response?.type !== 'thread_ledger.thread.append.v1.error'
      || response.request_id !== requestId || response.error_code !== 'thread_public_append_stale_lead') {
      throw new Error('Thread refusal evidence unavailable');
    }
    const result = await store.transact(async tx => {
      check(); const prior = await readRecord(tx, requestId);
      if (!prior || prior.intent.thread_id !== threadId || prior.state !== 'pending' || prior.dispatch_id !== null || !prior.dispatch_started) {
        throw new Error('Thread refusal evidence unavailable');
      }
      const next = { ...prior, state: 'refused_stale_lead', status_uncertain: false };
      await tx.put(key('request', requestId), next); check();
      return { state: next.state, dispatchId: null, lastStatusId: next.last_status_id };
    });
    check(); return result;
  }
  async function recordStatus({ threadId, originalRequestId, statusRequestId, response } = {}) {
    check(); threadKey(threadId);
    if (!present(originalRequestId) || !present(statusRequestId)) throw new TypeError('Thread status IDs are required');
    const result = await store.transact(async tx => {
      check(); const prior = await readRecord(tx, originalRequestId);
      if (!prior || prior.intent.thread_id !== threadId) throw new Error('Thread status unavailable');
      const readKey = key('status-read', statusRequestId), reserved = await tx.get(readKey); check();
      if (!reserved || reserved.state !== 'reserved' || reserved.thread_id !== threadId
        || reserved.request_id !== originalRequestId) throw new Error('Status request ID unavailable or already used');
      const decoded = acceptedStatus(response, threadId, statusRequestId, originalRequestId, prior.dispatch_id);
      let nextState;
      try { if (decoded) nextState = advance(prior.state, decoded.state); }
      catch (_) { nextState = null; }
      await tx.put(readKey, { ...reserved, state: 'consumed' }); check();
      if (!decoded || nextState === null) {
        await tx.put(key('request', originalRequestId), { ...prior, status_uncertain: true }); check();
        return { invalid: true };
      }
      const next = { ...prior, state: nextState,
        dispatch_id: prior.dispatch_id || decoded.dispatch_id || null, last_status_id: statusRequestId,
        status_uncertain: decoded.state === 'unknown' };
      await tx.put(key('request', originalRequestId), next); check();
      return { state: next.state, dispatchId: next.dispatch_id, lastStatusId: next.last_status_id };
    });
    check();
    if (result.invalid) throw new Error('Thread status evidence unavailable or conflicting');
    return result;
  }
  async function persistConfirmedRetry({ threadId, originalRequestId, newRequestId, statusRequestId, response, confirmed = false, requireNew = false } = {}) {
    check(); threadKey(threadId);
    if (confirmed !== true || !present(originalRequestId) || !present(newRequestId)
      || newRequestId === originalRequestId || !present(statusRequestId)) throw new TypeError('Explicit retry is required');
    const result = await store.transact(async tx => {
      check(); const prior = await readRecord(tx, originalRequestId);
      if (!prior || prior.intent.thread_id !== threadId || prior.state !== 'not_delivered' || prior.status_uncertain
        || prior.last_status_id !== statusRequestId || !prior.dispatch_id) throw new Error('Retry evidence unavailable');
      const decoded = acceptedStatus(response, threadId, statusRequestId, originalRequestId, prior.dispatch_id);
      if (!decoded || decoded.state !== 'not_delivered') throw new Error('Retry evidence unavailable');
      const successor = snapshot({ ...prior.intent, request_id: newRequestId, retry_of: originalRequestId });
      const claimKey = key('successor', originalRequestId), claim = await tx.get(claimKey); check();
      if (claim != null && claim !== newRequestId) throw new Error('Retry successor already claimed');
      const existing = await readRecord(tx, newRequestId);
      if (existing) {
        if (claim !== newRequestId || JSON.stringify(existing.intent) !== JSON.stringify(successor)) throw new Error('Retry intent conflict');
        if (requireNew) throw new Error('Retry intent already exists');
        return successor;
      }
      if (claim != null) throw new Error('Retry claim is incomplete');
      const threadIndexKey = key('thread-requests', threadId);
      const requests = await tx.get(threadIndexKey); check();
      if (!Array.isArray(requests) || requests.some(id => !present(id)) || requests.includes(newRequestId)) throw new Error('Thread request index is invalid');
      const retryProof = { confirmed: true, statusRequestId, dispatchId: prior.dispatch_id,
        response: { type: decoded.type, thread_id: decoded.thread_id, request_id: decoded.request_id,
          original_request_id: decoded.original_request_id, state: decoded.state, dispatch_id: decoded.dispatch_id } };
      await tx.put(key('request', newRequestId), { intent: successor, dispatch_id: null, state: 'pending', last_status_id: null,
        status_uncertain: false, dispatch_started: false, retry_proof: retryProof }); check();
      await tx.put(threadIndexKey, [...requests, newRequestId]); check();
      await tx.put(claimKey, newRequestId); check();
      return successor;
    });
    check(); return freeze(result);
  }
  return { records, readDraft, readDraftSnapshot, saveDraft, persistConfirmedIntent, readIntent, readUnstarted, listIntents, markTransportStarted, readStatus, reserveStatusRead, recordAppend, recordRefusal, recordStatus,
    persistConfirmedRetry, invalidate() { active = false; } };
}
module.exports = { createThreadOutbox };
