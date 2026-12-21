'use strict';

const { canWriteThreadRecord, closedRevision } = require('../../pentacle-chat-core/src/services/threadRecord.ts');
const { bindThreadCapability } = require('./thread_capability');
const { decodeThreadShow, hasThreadAppendTarget } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');

// The scope is delivered by the authenticated host; it is a namespace, not a
// credential. This object owns only transient shell generations and never sends.
function createThreadShellBoundary({ readScope, onInvalidate = () => {} } = {}) {
  if (typeof readScope !== 'function') throw new TypeError('Scope reader required');
  let revision = 0, selectionRevision = 0, showRevision = 0;
  let priorNamespace = null, scope = null, selected = null, show = null;
  function invalidate() {
    revision++; selectionRevision++; showRevision++; scope = null; selected = null; show = null;
    onInvalidate();
  }
  async function open() {
    invalidate(); const ticket = revision;
    const result = await readScope();
    if (ticket !== revision || !result || typeof result.namespace !== 'string'
      || !/^[0-9a-f]{64}$/.test(result.namespace) || typeof result.connectionGeneration !== 'string'
      || !result.connectionGeneration) return false;
    if (priorNamespace && priorNamespace !== result.namespace) return false;
    priorNamespace = result.namespace; scope = { ...result }; return true;
  }
  function select(threadId) {
    selectionRevision++; showRevision++; show = null; selected = typeof threadId === 'string' && threadId ? threadId : null;
    onInvalidate();
  }
  function applyShow(response) {
    showRevision++; show = null;
    if (!scope || !selected) return false;
    const decoded = decodeThreadShow(response, selected);
    if (!hasThreadAppendTarget(decoded, selected, true) && !canWriteThreadRecord(decoded, selected, true)
      && !closedRevision(decoded, selected)) return false;
    show = decoded; return true;
  }
  function current() {
    return { verified: !!scope && !!show, scope: scope?.namespace, connectionGeneration: scope?.connectionGeneration,
      threadId: selected, selectionGeneration: String(selectionRevision), showRevision: String(showRevision),
      record: show?.append_protocol === 'composite_v2' || !!closedRevision(show, selected), lead: show?.append_target };
  }
  function capture() { const captured = current(); return bindThreadCapability({ captured, current }); }
  function captureRead() {
    const captured = { scope: scope?.namespace, connectionGeneration: scope?.connectionGeneration,
      threadId: selected, selectionGeneration: String(selectionRevision) };
    if (!captured.scope || !captured.connectionGeneration || !captured.threadId) throw new Error('Thread scope unavailable');
    return intent => !!scope && scope.namespace === captured.scope && scope.connectionGeneration === captured.connectionGeneration
      && selected === captured.threadId && String(selectionRevision) === captured.selectionGeneration
      && (!intent || intent.thread_id === captured.threadId);
  }
  return { open, select, applyShow, capture, captureRead, invalidate, current };
}
module.exports = { createThreadShellBoundary };
