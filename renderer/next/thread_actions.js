'use strict';

// Explicitly injected capability only. This module neither creates a bridge
// nor establishes a principal. The owner must invalidate it on reconnect.
const { prepareThreadAppend, createThreadStatusPreparer } = require('./thread_commands');

function createThreadActions({ outbox, transport, nextId, isCurrent, isCurrentRead = isCurrent,
  captureWrite = () => isCurrent, allowDetachedReceipts = false } = {}) {
  if (!outbox || typeof transport !== 'function' || typeof nextId !== 'function' || typeof isCurrent !== 'function'
    || typeof isCurrentRead !== 'function' || typeof captureWrite !== 'function') {
    throw new TypeError('Thread action dependencies are required');
  }
  let active = true, outstandingReceipts = 0, outboxClosed = false;
  const closeWhenIdle = () => { if (!active && outstandingReceipts === 0 && !outboxClosed) { outboxClosed = true; outbox.invalidate(); } };
  const check = (intent, guard = isCurrent) => { if (!active || typeof guard !== 'function' || guard(intent) !== true) throw new Error('Thread scope unavailable'); };
  const checkRead = intent => { if (!active || typeof isCurrentRead !== 'function' || isCurrentRead(intent) !== true) throw new Error('Thread scope unavailable'); };
  const statusCommand = createThreadStatusPreparer(nextId);
  async function deliver(command, saved, guard, onHandoff) {
    check(saved, guard); outstandingReceipts++;
    try {
      const pending = transport(command.prefix, command.payload, command.options);
      onHandoff();
      const response = await pending;
      // Receipt authority is read-only: it ignores later show revisions but
      // still requires the original scope, connection, selection and request.
      if ((!active && !allowDetachedReceipts) || isCurrentRead(saved) !== true) throw new Error('Thread scope unavailable');
      const state = response?.type === 'thread_ledger.thread.append.v1.error'
        ? await outbox.recordRefusal({ threadId: saved.thread_id, requestId: saved.request_id, response })
        : await outbox.recordAppend({ threadId: saved.thread_id, requestId: saved.request_id, response });
      if ((!active && !allowDetachedReceipts) || isCurrentRead(saved) !== true) throw new Error('Thread scope unavailable');
      return state;
    } finally { outstandingReceipts--; closeWhenIdle(); }
  }

  async function send({ intent, show, fresh, draftVersion, confirmed = false, onBeforePersist = () => {}, onCommitted = () => {}, onStarted = () => {}, onHandoff = () => {} } = {}) {
    const guard = captureWrite(); check(intent, guard);
    if (confirmed !== true) throw new TypeError('Explicit Send is required');
    if (!Number.isSafeInteger(draftVersion) || draftVersion < 1) throw new TypeError('Persisted draft version is required');
    const command = prepareThreadAppend(intent, show, fresh);
    onBeforePersist();
    const saved = await outbox.persistConfirmedIntent(intent, { confirmed: true, requireNew: true, draftVersion });
    check(saved, guard); onCommitted(saved);
    await outbox.markTransportStarted({ threadId: saved.thread_id, requestId: saved.request_id });
    check(saved, guard); onStarted(saved);
    return await deliver(command, saved, guard, onHandoff);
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
  return { send, sendUnstarted, restore, reconcile, retry, invalidate() {
    active = false;
    if (!allowDetachedReceipts && !outboxClosed) { outboxClosed = true; outbox.invalidate(); }
    else closeWhenIdle();
  } };
}
module.exports = { createThreadActions };
