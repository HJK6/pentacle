'use strict';

// Explicitly injected capability only. This module neither creates a bridge
// nor establishes a principal. The owner must invalidate it on reconnect.
const { createThreadReplayBackoff, decodeThreadRecord, threadRecordLookup, threadPendingLookup, decodeThreadPending, closedDecision } = require('../../pentacle-chat-core/src/services/threadRecord.ts');
const { prepareThreadAppend, createThreadStatusPreparer } = require('./thread_commands');

function createThreadActions({ outbox, transport, nextId, isCurrent, isCurrentRead = isCurrent,
  online = () => true, captureWrite = () => isCurrent, allowDetachedReceipts = false, latestRead = () => 0, onConfirmed = () => {} } = {}) {
  if (!outbox || typeof transport !== 'function' || typeof nextId !== 'function' || typeof isCurrent !== 'function'
    || typeof isCurrentRead !== 'function' || typeof captureWrite !== 'function') {
    throw new TypeError('Thread action dependencies are required');
  }
  let active = true, outstandingReceipts = 0, outboxClosed = false;
  const closeWhenIdle = () => { if (!active && outstandingReceipts === 0 && !outboxClosed) { outboxClosed = true; outbox.invalidate(); } };
  const check = (intent, guard = isCurrent) => { if (!active || typeof guard !== 'function' || guard(intent) !== true) throw new Error('Thread scope unavailable'); };
  const checkRead = intent => { if (!active || typeof isCurrentRead !== 'function' || isCurrentRead(intent) !== true) throw new Error('Thread scope unavailable'); };
  const statusCommand = createThreadStatusPreparer(nextId);
  async function deliver(command, saved, guard, onHandoff, { replay = false } = {}) {
    check(saved, guard); outstandingReceipts++;
    try {
      const pending = transport(command.prefix, command.payload, command.options);
      onHandoff();
      const response = await pending;
      // Receipt authority is read-only: it ignores later show revisions but
      // still requires the original scope, connection, selection and request.
      if ((!active && !allowDetachedReceipts) || isCurrentRead(saved) !== true) throw new Error('Thread scope unavailable');
      let state;
      if (command.prefix === 'thread_ledger.thread.append.v2') {
        const receiptRead = latestRead();
        state = await outbox.records.accept(command.payload, response, { replay });
        if (['saved', 'answered', 'dropped'].includes(state.state)) onConfirmed(saved.request_id, receiptRead);
      } else {
        const evidence = { threadId: saved.thread_id, requestId: saved.request_id, response };
        state = response?.type === 'thread_ledger.thread.append.v1.error'
          ? await outbox.recordRefusal(evidence) : await outbox.recordAppend(evidence);
      }
      if ((!active && !allowDetachedReceipts) || isCurrentRead(saved) !== true) throw new Error('Thread scope unavailable');
      return state;
    } finally { outstandingReceipts--; closeWhenIdle(); }
  }

  async function send({ intent, show, fresh, draftVersion, confirmed = false, onBeforePersist = () => {}, onCommitted = () => {}, onStarted = () => {}, onHandoff = () => {} } = {}) {
    const guard = captureWrite(); check(intent, guard);
    if (confirmed !== true) throw new TypeError('Explicit Send is required');
    const standaloneVoice = intent?.type === 'thread_ledger.thread.append.v2' && intent.voice && draftVersion === undefined;
    if (!standaloneVoice && (!Number.isSafeInteger(draftVersion) || draftVersion < 1)) throw new TypeError('Persisted draft version is required');
    const command = prepareThreadAppend(intent, show, fresh);
    onBeforePersist();
    if (command.prefix === 'thread_ledger.thread.append.v2') {
      const persisted = await outbox.records.persist(command.payload, draftVersion);
      check(persisted, guard); onCommitted(persisted);
      return startRecord(command, guard, onStarted, onHandoff);
    }
    const saved = await outbox.persistConfirmedIntent(intent, { confirmed: true, requireNew: true, draftVersion });
    check(saved, guard); onCommitted(saved);
    await outbox.markTransportStarted({ threadId: saved.thread_id, requestId: saved.request_id });
    check(saved, guard); onStarted(saved);
    return await deliver(command, saved, guard, onHandoff);
  }
  async function startRecord(command, guard, onStarted, onHandoff, claim = () => outbox.records.start(command.payload)) {
    check(command.payload, guard);
    if (!online()) return { state: 'not_submitted' };
    const saved = await claim();
    check(saved, guard); onStarted(saved);
    return deliver(command, saved, guard, onHandoff);
  }
  async function retryRecord({ intent, show, fresh, confirmed, onStarted = () => {}, onHandoff = () => {} }) {
    const guard = captureWrite(); check(intent, guard);
    if (confirmed !== true || intent.type !== 'thread_ledger.thread.append.v2') throw new Error('Explicit retry required');
    const decision = closedDecision(show, intent.thread_id, intent.closed_decision);
    const command = prepareThreadAppend({ ...intent, closed_decision: decision }, show, fresh);
    return startRecord(command, guard, onStarted, onHandoff, () => outbox.records.reclaim(intent, decision));
  }
  const replayDue = createThreadReplayBackoff();
  async function readRecord({ intent, state }) {
    const request = threadRecordLookup(intent, nextId());
    const response = await transport(request.type, request);
    checkRead(intent);
    const receiptRead = latestRead();
    const result = await outbox.records.accept(request, response);
    if (state === 'unknown' && ['saved', 'answered', 'dropped'].includes(result.state)) onConfirmed(intent.request_id, receiptRead);
    checkRead(intent);
    const missing = result.state === 'unknown' && decodeThreadRecord(response, request)?.state === 'unknown';
    return { request, response, result, missing };
  }
  async function lookupRecord(item, getShow) {
    checkRead(item.intent);
    if (!['unknown', 'saved'].includes(item.state)) throw new Error('Thread record lookup unavailable');
    const { request, response, result, missing } = await readRecord(item);
    if (replayDue(request.original_request_id, missing) && getShow && online() && isCurrent(result.intent)) {
      const show = await getShow(item.intent.thread_id);
      const guard = captureWrite();
      const decision = result.intent.closed_decision;
      if (decision && show.revision && show.revision !== decision.expected_revision) {
        // The service refuses the old revision from here on. The message can
        // have caused the change, so only a miss read after it is proof.
        const latest = await readRecord(result);
        return latest.missing ? outbox.records.restoreUnsaved(result.intent) : latest.result;
      }
      const current = await outbox.records.accept(request, response);
      if (current.state !== 'unknown' || !online()) return current;
      const command = prepareThreadAppend(current.intent, show, true);
      return deliver(command, current.intent, guard, () => {}, { replay: true });
    }
    return result;
  }
  async function readPending(threadId, afterKey) {
    const request = threadPendingLookup(threadId, nextId(), afterKey);
    checkRead(request);
    const response = await transport(request.type, request);
    checkRead(request);
    const page = decodeThreadPending(response, request);
    if (!page) throw new Error('Invalid pending thread page');
    return { ...page, receiptRead: latestRead() };
  }
  async function restore(threadId) { const identity = { thread_id: threadId }; checkRead(identity); const saved = await outbox.listIntents(threadId); checkRead(identity); return saved; }
  async function reconcile(threadId, requestId) {
    checkRead({ thread_id: threadId }); const intent = await outbox.readIntent(threadId, requestId); checkRead({ thread_id: threadId });
    if (!intent) throw new Error('Thread intent unavailable');
    const command = statusCommand(intent);
    await outbox.reserveStatusRead({ threadId, originalRequestId: requestId, statusRequestId: command.payload.request_id });
    checkRead(intent); const response = await transport(command.prefix, command.payload, command.options);
    checkRead(intent);
    const state = await outbox.recordStatus({ threadId, originalRequestId: requestId,
      statusRequestId: command.payload.request_id, response });
    checkRead(intent); return { state, response, statusRequestId: command.payload.request_id };
  }
  async function retry({ threadId, originalRequestId, newRequestId, statusRequestId, response, show, fresh, confirmed = false, onCommitted = () => {}, onStarted = () => {}, onHandoff = () => {} } = {}) {
    const guard = captureWrite(); check(undefined, guard);
    if (confirmed !== true) throw new TypeError('Explicit retry is required');
    const original = await outbox.readIntent(threadId, originalRequestId);
    const state = await outbox.readStatus(threadId, originalRequestId); check(undefined, guard);
    if (!original || !state) throw new Error('Thread intent unavailable');
    const successor = { ...original, request_id: newRequestId, retry_of: originalRequestId };
    check(successor, guard);
    const command = prepareThreadAppend(successor, show, fresh,
      { confirmed: true, response, statusRequestId, dispatchId: state.dispatchId });
    const saved = await outbox.persistConfirmedRetry({ threadId, originalRequestId, newRequestId, statusRequestId,
      response, confirmed: true, requireNew: true });
    check(saved, guard); onCommitted(saved);
    await outbox.markTransportStarted({ threadId, requestId: saved.request_id });
    check(saved, guard); onStarted(saved);
    return await deliver(command, saved, guard, onHandoff);
  }
  async function sendUnstarted({ threadId, requestId, input, show, fresh, draftVersion, confirmed = false,
    onBeforePersist = () => {}, onCommitted = () => {}, onStarted = () => {}, onHandoff = () => {} } = {}) {
    const guard = captureWrite(); check(undefined, guard);
    if (confirmed !== true || (draftVersion !== undefined && (!Number.isSafeInteger(draftVersion) || draftVersion < 1))) throw new TypeError('Explicit Send is required');
    const prior = await outbox.readUnstarted(threadId, requestId);
    if (!prior || prior.intent.input !== input) throw new Error('Thread intent changed');
    const command = prepareThreadAppend(prior.intent, show, fresh, prior.retryEvidence || undefined);
    check(prior.intent, guard);
    onBeforePersist();
    const saved = await outbox.markTransportStarted({ threadId, requestId, draftVersion });
    check(saved, guard); onCommitted(saved); onStarted(saved);
    return await deliver(command, saved, guard, onHandoff);
  }
  return { send, sendUnstarted, restore, reconcile, retry, retryRecord, lookupRecord, readPending, invalidate() {
    active = false;
    if (!allowDetachedReceipts && !outboxClosed) { outboxClosed = true; outbox.invalidate(); }
    else closeWhenIdle();
  } };
}
module.exports = { createThreadActions };
