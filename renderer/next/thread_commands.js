'use strict';

// Pure command preparation only: callers must persist an authorized immutable
// intent before invoking a transport. No send, retry or storage occurs here.
const { decodeThreadShow, hasThreadAppendTarget, decodeThreadAppendStatus } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const { acceptsThreadMedia, matchesRecordTarget, threadRecordAppend } = require('../../pentacle-chat-core/src/services/threadRecord.ts');
const present = value => typeof value === 'string' && value.length > 0;

function prepareThreadAppend(intent, showResponse, fresh, retryEvidence) {
  if (intent?.type === 'thread_ledger.thread.append.v2') {
    if (!acceptsThreadMedia(intent, showResponse) || retryEvidence || Object.hasOwn(intent, 'retry_of') || Object.hasOwn(intent, 'expected_lead')
      || !matchesRecordTarget(decodeThreadShow(showResponse, intent.thread_id), intent.thread_id, fresh, intent.closed_decision)) {
      throw new TypeError('Thread record unavailable');
    }
    const payload = Object.freeze(threadRecordAppend(intent));
    return Object.freeze({ payload, prefix: payload.type,
      options: Object.freeze({ requestId: intent.request_id, rawResponse: true }) });
  }
  if (!intent || !present(intent.thread_id) || !present(intent.request_id)
    || typeof intent.input !== 'string' || !intent.input.trim()
    || !intent.expected_lead || !present(intent.expected_lead.stream_id)
    || !present(intent.expected_lead.generation)) {
    throw new TypeError('Invalid thread append intent');
  }
  if (Object.hasOwn(intent, 'retry_of')) {
    const status = retryEvidence && decodeThreadAppendStatus(retryEvidence.response, intent.thread_id,
      retryEvidence.statusRequestId, intent.retry_of, retryEvidence.dispatchId);
    if (!present(intent.retry_of) || intent.retry_of === intent.request_id || retryEvidence?.confirmed !== true
      || !present(retryEvidence.dispatchId) || !status || status.state !== 'not_delivered'
      || status.dispatch_id !== retryEvidence.dispatchId) throw new TypeError('Invalid thread retry evidence');
  }
  const show = decodeThreadShow(showResponse, intent.thread_id);
  if (!hasThreadAppendTarget(show, intent.thread_id, fresh)
    || show.append_target.stream_id !== intent.expected_lead.stream_id
    || show.append_target.generation !== intent.expected_lead.generation) {
    throw new TypeError('Thread destination is unavailable or changed');
  }
  const expectedLead = Object.freeze({ stream_id: intent.expected_lead.stream_id, generation: intent.expected_lead.generation });
  const payload = Object.freeze({ type: 'thread_ledger.thread.append.v1', thread_id: intent.thread_id,
    request_id: intent.request_id, input: intent.input, expected_lead: expectedLead,
    ...(Object.hasOwn(intent, 'retry_of') ? { retry_of: intent.retry_of } : {}) });
  return Object.freeze({ payload, prefix: 'thread_ledger.thread.append.v1',
    options: Object.freeze({ requestId: intent.request_id, rawResponse: true }) });
}

// A read ID must be new for each lookup, distinct from the original intent.
// The caller supplies a cryptographically strong fresh ID generator; there is
// deliberately no timestamp or random-number fallback here.
function createThreadStatusPreparer(nextId) {
  if (typeof nextId !== 'function') throw new TypeError('A fresh ID generator is required');
  const used = new Set();
  return intent => {
    if (!intent || !present(intent.thread_id) || !present(intent.request_id)) throw new TypeError('Invalid thread intent');
    const requestId = nextId();
    if (!present(requestId) || requestId === intent.request_id || used.has(requestId)) throw new TypeError('Status ID must be new');
    used.add(requestId);
    const payload = Object.freeze({ type: 'thread_ledger.thread.append.status', thread_id: intent.thread_id,
      original_request_id: intent.request_id, request_id: requestId });
    return Object.freeze({ payload, prefix: 'thread_ledger.thread.append.status',
      options: Object.freeze({ requestId, rawResponse: true }) });
  };
}

module.exports = { prepareThreadAppend, createThreadStatusPreparer };
