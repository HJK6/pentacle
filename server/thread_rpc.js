'use strict';

const { decodeThreadShow, hasThreadAppendTarget } = require('../pentacle-chat-core/src/services/threadTimeline.ts');
const { runScopedThreadOperation } = require('./thread_scope');
const { dispatchAuthorizedAppend } = require('./thread_append_guard');
const present = value => typeof value === 'string' && value.length > 0;

// Web-only scoped routes. No generic RPC, session creation, or retry is added.
function createThreadRpc({ client, authority } = {}) {
  if (!client || !authority?.isCurrent) throw new TypeError('Thread RPC dependencies required');
  const shows = new WeakMap(), showEpoch = new WeakMap();
  const current = (sender, scope) => authority.isCurrent(sender, scope);
  const scoped = (sender, scope, operation) => runScopedThreadOperation({ authority, sender, namespace: scope, operation });
  const read = (sender, scope, payload, prefix, requestId) => scoped(sender, scope, () => client.sendCommand(payload, prefix, {
    rawResponse: true, timeoutMs: 10000, ...(requestId ? { requestId } : {}),
    beforeSend() { if (!current(sender, scope)) throw new Error('Thread scope unavailable'); },
  }));
  function list(event, scope) {
    return read(event.sender, scope, { type: 'thread_ledger.thread.list', include_context: true, overview: true }, 'thread_ledger.thread.list');
  }
  async function show(event, scope, threadId) {
    if (!present(threadId)) throw new TypeError('Thread unavailable');
    const sender = event.sender, epoch = (showEpoch.get(sender) || 0) + 1;
    showEpoch.set(sender, epoch); shows.delete(sender);
    const reply = await read(sender, scope, { type: 'thread_ledger.thread.show', thread_id: threadId, include_context: true }, 'thread_ledger.thread.show');
    if (showEpoch.get(sender) !== epoch || !current(sender, scope)) throw new Error('Thread scope unavailable');
    const decoded = decodeThreadShow(reply, threadId);
    if (hasThreadAppendTarget(decoded, threadId, true)) shows.set(sender, { scope, threadId, lead: { ...decoded.append_target },
      daemonSocket: client._ws, daemonGeneration: client._socketGeneration });
    return reply;
  }
  function timeline(event, scope, threadId, afterKey) {
    if (!present(threadId) || (afterKey != null && (!Array.isArray(afterKey) || afterKey.length !== 4
      || afterKey.some(value => typeof value !== 'string')))) throw new TypeError('Thread unavailable');
    return read(event.sender, scope, { type: 'thread_ledger.timeline', thread: threadId, full: true,
      ...(afterKey ? { after_key: afterKey.slice() } : {}) }, 'thread_ledger.timeline');
  }
  function status(event, scope, threadId, originalRequestId, requestId) {
    if (![threadId, originalRequestId, requestId].every(present) || originalRequestId === requestId) throw new TypeError('Thread unavailable');
    return read(event.sender, scope, { type: 'thread_ledger.thread.append.status', thread_id: threadId,
      original_request_id: originalRequestId, request_id: requestId }, 'thread_ledger.thread.append.status', requestId);
  }
  function append(event, scope, payload) {
    const sender = event.sender;
    return scoped(sender, scope, async () => {
      try { return await dispatchAuthorizedAppend({ client, payload, sender,
      authorized: candidate => current(candidate, scope), destinationCurrent: (candidate, snapshot) => {
        const accepted = shows.get(candidate);
        return !!accepted && accepted.scope === scope && accepted.threadId === snapshot.thread_id
          && accepted.daemonSocket === client._ws && accepted.daemonGeneration === client._socketGeneration
          && accepted.lead.stream_id === snapshot.expected_lead.stream_id
          && accepted.lead.generation === snapshot.expected_lead.generation;
      } }); }
      catch (error) {
        // Only the exact request-bound daemon refusal is known to precede a
        // new admission. Never forward its raw message or infer from .code.
        if (error?.type === 'thread_ledger.thread.append.v1.error'
          && error.request_id === payload?.request_id && error.error_code === 'thread_public_append_stale_lead') {
          return { type: error.type, request_id: error.request_id, error_code: error.error_code };
        }
        throw error;
      }
    });
  }
  function invalidate(sender) { shows.delete(sender); showEpoch.set(sender, (showEpoch.get(sender) || 0) + 1); }
  return { list, show, timeline, status, append, invalidate };
}
module.exports = { createThreadRpc };
