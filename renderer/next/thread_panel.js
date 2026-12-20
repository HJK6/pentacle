'use strict';
const { mountThreads } = require('./threads');
const { createFixtureReadAdapter } = require('./thread_read_session');
const { openThreadIndexedStore } = require('./thread_indexed_store');
const { createThreadOutbox } = require('./thread_outbox');
const { createThreadActions } = require('./thread_actions');
const { mountThreadComposer } = require('./thread_composer');
const { renderThreadHistory } = require('./thread_history');
const { createThreadDraftQueue } = require('./thread_draft_queue');

// All IO is scoped to the directly authenticated host response. No session or
// thread is created; any lost scope tears down the entire face.
async function mountThreadPanel(host, { cc, boundary, transcriptView, env = host.ownerDocument.defaultView,
  onClose = () => {}, onScopeLost = () => {}, openStore = openThreadIndexedStore, getInventory = () => ({}) } = {}) {
  if (!cc || !boundary || !(await boundary.open())) throw new Error('Threads unavailable');
  const initial = boundary.current(), namespace = initial.scope;
  if (!namespace) throw new Error('Threads unavailable');
  const store = await openStore({ indexedDB: env.indexedDB, name: 'pentacle-thread-drafts-v1' });
  if (boundary.current().scope !== namespace || boundary.current().connectionGeneration !== initial.connectionGeneration) {
    store.close(); throw new Error('Threads unavailable');
  }
  let disposed = false, view, session, lastShow = null, selectedReady = Promise.resolve(), activeComposer = null;
  let refreshTimer = null, refreshEpoch = 0;
  let selectionLead = null, selectionObserved = false, selectionLocked = false, preparationTail = Promise.resolve();
  function acquirePreparation() {
    const selected = boundary.current(), previous = preparationTail;
    let release; preparationTail = new Promise(resolve => { release = resolve; });
    let released = false;
    const unlock = () => { if (!released) { released = true; release(); } };
    return previous.then(() => {
      const current = boundary.current();
      if (disposed || selectionLocked || !selected.threadId || current.threadId !== selected.threadId
        || current.selectionGeneration !== selected.selectionGeneration || current.scope !== selected.scope
        || current.connectionGeneration !== selected.connectionGeneration) { unlock(); throw new Error('Thread selection unavailable'); }
      return unlock;
    });
  }
  function stopRefresh() { refreshEpoch++; if (refreshTimer != null) env.clearTimeout(refreshTimer); refreshTimer = null; }
  function scheduleRefresh(threadId, epoch) {
    if (disposed || epoch !== refreshEpoch || boundary.current().threadId !== threadId) return;
    refreshTimer = env.setTimeout(async () => {
      refreshTimer = null;
      if (disposed || epoch !== refreshEpoch || boundary.current().threadId !== threadId) return;
      try {
        await session.refreshLatest(); await activeComposer?.refreshStatuses?.();
      } catch (_) {} finally { scheduleRefresh(threadId, epoch); }
    }, 5000);
  }
  async function checkScope(detached = false) {
    const value = await cc.threadScopeGet();
    if ((!detached && disposed) || !value || value.namespace !== namespace || value.connectionGeneration !== initial.connectionGeneration
      || (!detached && (boundary.current().scope !== namespace || boundary.current().connectionGeneration !== initial.connectionGeneration))) {
      if (!disposed) { boundary.invalidate(); onScopeLost(); }
      throw new Error('Thread scope unavailable');
    }
  }
  const scopedStore = { async transact(work) {
    await checkScope(); const result = await store.transact(work); await checkScope(); return result;
  } };
  // Previously accepted keystrokes may finish after an ordinary close or
  // selection switch, but only under the same still-authenticated socket scope.
  const detachedStore = { async transact(work) {
    await checkScope(true); const result = await store.transact(work); await checkScope(true); return result;
  } };
  const draftOutbox = createThreadOutbox({ store: detachedStore, scope: namespace, clientId: 'web-profile' });
  const draftQueue = createThreadDraftQueue({ namespace, outbox: draftOutbox });
  const request = async payload => {
    const started = boundary.current();
    try {
      if (payload.type === 'thread_ledger.thread.list') return await cc.threadList(namespace);
      if (payload.type === 'thread_ledger.thread.show') {
        const selection = boundary.current(); const result = await cc.threadShow(namespace, payload.thread_id);
        const current = boundary.current();
        if (!disposed && current.threadId === payload.thread_id && current.selectionGeneration === selection.selectionGeneration) {
          const eligible = boundary.applyShow(result), lead = boundary.current().lead;
          if (!selectionObserved) {
            selectionObserved = true;
            if (eligible && lead) selectionLead = { ...lead }; else selectionLocked = true;
          } else if (!eligible || !selectionLead || !lead || selectionLead.stream_id !== lead.stream_id
            || selectionLead.generation !== lead.generation) selectionLocked = true;
          lastShow = result;
        }
        return result;
      }
      if (payload.type === 'thread_ledger.timeline') return await cc.threadTimeline(namespace, payload.thread, payload.after_key || null);
      throw new Error('Unsupported thread read');
    } catch (error) {
      const now = boundary.current();
      const superseded = started.threadId !== now.threadId || started.selectionGeneration !== now.selectionGeneration;
      if (!disposed && !superseded) {
        let currentScope = null;
        try { currentScope = await cc.threadScopeGet(); } catch (_) {}
        if (!disposed && (!currentScope || currentScope.namespace !== namespace
          || currentScope.connectionGeneration !== initial.connectionGeneration)) { boundary.invalidate(); onScopeLost(); }
      }
      throw error;
    }
  };
  function refresh(state) {
    if (disposed || !view) return;
    if (!state.selected && boundary.current().threadId) { boundary.select(null); lastShow = null; }
    view.update(state.list.map(row => row.id !== state.selected ? row : {
      ...row, ...(state.context || {}), title: state.context?.title || (state.error ? 'Thread unavailable' : row.title),
      ...(state.error && !state.context ? { subtitle: '', lane: '', hue: 'neutral' } : {}),
      history: state.history, historyError: !!state.error, hasOlder: state.started && state.nextKey !== null, loadingOlder: state.loading,
    }));
  }
  session = createFixtureReadAdapter({ request, onChange: refresh, getInventory });
  function mountComposer(hostNode, thread) {
    let closed = false, composer = null;
    const threadId = thread.id, ready = selectedReady;
    void ready.then(async () => {
      if (closed || disposed || boundary.current().threadId !== threadId) return;
      const readCurrent = boundary.captureRead();
      let writeCapability = null;
      try { if (!selectionLocked) writeCapability = boundary.capture(); } catch (_) {}
      const originalLead = selectionLead && { ...selectionLead };
      const outbox = createThreadOutbox({ store: scopedStore, scope: namespace, clientId: 'web-profile' });
      const actions = createThreadActions({ outbox, isCurrent: intent => !selectionLocked && writeCapability?.isCurrent(intent) === true,
        captureWrite: () => { const captured = writeCapability; return intent => !selectionLocked && captured?.isCurrent(intent) === true; },
        isCurrentRead: readCurrent, allowDetachedReceipts: true, nextId: () => env.crypto.randomUUID(),
        transport: (prefix, payload) => prefix === 'thread_ledger.thread.append.v1'
          ? cc.threadAppend(namespace, payload)
          : cc.threadStatus(namespace, payload.thread_id, payload.original_request_id, payload.request_id) });
      const selectedState = session.snapshot();
      const composerThread = selectedState.error && !selectedState.context ? { ...thread, title: 'Thread unavailable' } : thread;
      const mounted = await mountThreadComposer(hostNode, { thread: composerThread, outbox, draftQueue, actions, env,
        onReply: () => { void session.refreshLatest(); },
        isCurrent: () => !selectionLocked && writeCapability?.isCurrent() === true, isCurrentRead: readCurrent, acquirePreparation,
        getShow: async () => {
          if (!readCurrent() || selectionLocked) throw new Error('Thread unavailable');
          await request({ type: 'thread_ledger.thread.show', thread_id: threadId, include_context: true });
          if (!readCurrent()) throw new Error('Thread unavailable');
          const currentLead = boundary.current().lead;
          if (selectionLocked || !originalLead || !currentLead || originalLead.stream_id !== currentLead.stream_id
            || originalLead.generation !== currentLead.generation) {
            writeCapability = null; throw new Error('Thread lead changed; reselect the thread');
          }
          try { writeCapability = boundary.capture(); } catch (_) { writeCapability = null; }
          if (!writeCapability?.isCurrent() || !lastShow) throw new Error('Thread unavailable');
          return lastShow;
        },
        makeIntent: (id, input, show) => ({ thread_id: id, request_id: env.crypto.randomUUID(), input,
          expected_lead: { ...show.append_target } }) });
      if (closed || disposed || !readCurrent()) { actions.invalidate(); await mounted.dispose(); }
      else composer = { async dispose() { actions.invalidate(); await mounted.dispose(); },
        async refreshStatuses() { await mounted.refreshStatuses(); } };
    }).catch(() => { if (!closed && !disposed) hostNode.textContent = 'Thread draft unavailable.'; });
    const control = { async dispose() { closed = true; if (activeComposer === control) activeComposer = null; await composer?.dispose(); },
      async refreshStatuses() { await composer?.refreshStatuses?.(); } };
    activeComposer = control; return control;
  }
  view = mountThreads(host, { onClose, renderHistory: (node, entries) => renderThreadHistory(node, entries, transcriptView),
    mountDraftComposer: mountComposer, composerNote: '', onOlder: () => { void session.loadOlder(); },
    onSelect(id) {
      stopRefresh();
      selectionLead = null; selectionObserved = false; selectionLocked = false; preparationTail = Promise.resolve();
      boundary.select(id); lastShow = null;
      if (!id) { session.deselect(); selectedReady = Promise.resolve(); return; }
      const epoch = refreshEpoch;
      selectedReady = Promise.resolve().then(() => session.select(id)).finally(() => scheduleRefresh(id, epoch));
    } });
  await session.loadList();
  return { destroy() {
    if (disposed) return; disposed = true; stopRefresh(); boundary.invalidate();
    const cleanup = view.destroy();
    return Promise.resolve(cleanup).catch(() => {}).then(() => draftQueue.close()).finally(() => store.close());
  } };
}
module.exports = { mountThreadPanel };
