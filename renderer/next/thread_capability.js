'use strict';

// The shell must supply a server-verified capability, never derive it from a
// storage namespace. Generations must change on every transition, including
// switching away and back, and on each show refresh or reconnect.
const present = value => typeof value === 'string' && value.length > 0;
function bindThreadCapability({ captured, current } = {}) {
  if (typeof current !== 'function' || !captured || captured.verified !== true
    || !present(captured.scope) || !present(captured.connectionGeneration)
    || !present(captured.threadId) || !present(captured.selectionGeneration)
    || !present(captured.showRevision) || (captured.record !== true && (!present(captured.lead?.stream_id)
    || !present(captured.lead?.generation)))) throw new TypeError('Verified thread capability required');
  const snapshot = { scope: captured.scope, connectionGeneration: captured.connectionGeneration,
    threadId: captured.threadId, selectionGeneration: captured.selectionGeneration, showRevision: captured.showRevision,
    record: captured.record === true, leadStream: captured.lead?.stream_id, leadGeneration: captured.lead?.generation };
  let active = true;
  function isCurrent(intent) {
    if (!active) return false;
    const value = current();
    return (intent === undefined || (intent.thread_id === snapshot.threadId
      && (snapshot.record ? intent.type === 'thread_ledger.thread.append.v2'
        : intent.expected_lead?.stream_id === snapshot.leadStream && intent.expected_lead?.generation === snapshot.leadGeneration)))
      && value?.verified === true && value.scope === snapshot.scope
      && value.connectionGeneration === snapshot.connectionGeneration && value.threadId === snapshot.threadId
      && value.selectionGeneration === snapshot.selectionGeneration && value.showRevision === snapshot.showRevision
      && (value.record === true) === snapshot.record
      && (snapshot.record || (value.lead?.stream_id === snapshot.leadStream && value.lead?.generation === snapshot.leadGeneration));
  }
  return { isCurrent, invalidate() { active = false; } };
}
module.exports = { bindThreadCapability };
