'use strict';

const { threadRecordAppend, startMessage } = require('../pentacle-chat-core/src/services/threadRecord.ts');

function snapshotAppend(payload) {
  if (payload?.type === 'thread_ledger.thread.start.v2') {
    if (Object.keys(payload).some(key => !['type', 'request_id', 'input', 'linked_from', 'attachments', 'voice'].includes(key)))
      throw new TypeError('Invalid first message');
    return Object.freeze(startMessage(payload.request_id, payload.input, payload.linked_from, payload));
  }
  if (payload?.type === 'thread_ledger.thread.append.v2') {
    if (Object.hasOwn(payload, 'expected_lead') || Object.hasOwn(payload, 'retry_of')) throw new TypeError('Invalid thread append');
    return Object.freeze(threadRecordAppend(payload));
  }
  if (payload?.attachments !== undefined || payload?.voice !== undefined) throw new TypeError('Thread media unavailable');
  if (!payload || payload.type !== 'thread_ledger.thread.append.v1'
    || typeof payload.request_id !== 'string' || !payload.request_id
    || typeof payload.thread_id !== 'string' || !payload.thread_id
    || !payload.expected_lead || typeof payload.expected_lead.stream_id !== 'string'
    || !payload.expected_lead.stream_id || typeof payload.expected_lead.generation !== 'string'
    || !payload.expected_lead.generation || typeof payload.input !== 'string' || !payload.input.trim()
    || (Object.hasOwn(payload, 'retry_of') && (typeof payload.retry_of !== 'string' || !payload.retry_of
      || payload.retry_of === payload.request_id))) throw new TypeError('Invalid thread append');
  return Object.freeze({ type: payload.type, thread_id: payload.thread_id, request_id: payload.request_id,
    input: payload.input, expected_lead: Object.freeze({ stream_id: payload.expected_lead.stream_id,
      generation: payload.expected_lead.generation }), ...(Object.hasOwn(payload, 'retry_of') ? { retry_of: payload.retry_of } : {}) });
}

// An append may use ordinary queue accounting, but must not leave the queue
// after the synchronous authorization window closes. No retry is scheduled.
function dispatchAuthorizedAppend({ client, payload, sender, authorized, destinationCurrent } = {}) {
  if (!client || typeof client.sendCommand !== 'function' || typeof authorized !== 'function'
    || typeof destinationCurrent !== 'function') throw new TypeError('Invalid thread append');
  const snapshot = snapshotAppend(payload);
  const socket = client._ws;
  let armed = true;
  const beforeSend = () => {
    if (!armed || client._ws !== socket || !authorized(sender) || !destinationCurrent(sender, snapshot)) {
      throw new Error('Thread append authority unavailable');
    }
  };
  try {
    beforeSend();
    return client.sendCommand(snapshot, snapshot.type,
      { requestId: snapshot.request_id, rawResponse: true, beforeSend, timeoutMs: 10000 });
  } finally {
    armed = false;
  }
}
module.exports = { dispatchAuthorizedAppend };
