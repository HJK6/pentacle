'use strict';
const { threadRecordAppend, closedRevision } = require('../../pentacle-chat-core/src/services/threadRecord.ts');
const { decodeThreadShow } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const { createImageAttachments } = require('./image_attachments');
const { mountThreads } = require('./threads');
const { createFixtureReadAdapter } = require('./thread_read_session');
const { openThreadIndexedStore } = require('./thread_indexed_store');
const { createThreadOutbox } = require('./thread_outbox');
const { createThreadActions } = require('./thread_actions');
const { mountThreadComposer } = require('./thread_composer');
const { renderThreadHistory, threadChatEntries, withThreadSends } = require('./thread_history');
const { hydrateDesignPreviews } = require('./design_links');
const { promiseMarkers } = require('./promise_markers');
const { createThreadDraftQueue } = require('./thread_draft_queue');
const { createThreadChat } = require('./thread_chat');
const { threadOpeningView } = require('./thread_opening');

// The web bridge deliberately collapses rejected scoped RPCs to
// thread_unavailable. This includes denials whose daemon detail is private.
const readDenied = value => ['thread_unavailable', 'thread_ledger_unauthorized', 'thread_not_found', 'thread_disabled']
  .includes(value?.code ?? value?.error_code);
const bindingPair = value => [value?.stream_id, value?.generation];
const filingBindingKey = show => show && JSON.stringify([show.state, bindingPair(show.lead), bindingPair(show.chat),
  bindingPair(show.append_target ?? show.lead), show.lead_qualifies]);

// All IO is scoped to the authenticated host. Losing scope tears down the panel.
async function mountThreadPanel(host, { cc, boundary, transcriptView, env = host.ownerDocument.defaultView,
  leadChange = () => ({ name: 'A new agent' }),
  icons, initialThreadId, switchFrom, onFullScreen, onNavigate, onBinding, onFiling, onRevoke, onSwitch, attachTranscriptScroll, onClose = () => {}, onScopeLost = () => {}, openStore = openThreadIndexedStore, filingsFor,
  getInventory = () => ({}), subscribeInventory = () => () => {} } = {}) {
  if (!cc || !boundary || !(await boundary.open())) throw new Error('Threads unavailable');
  const initial = boundary.current(), namespace = initial.scope;
  if (!namespace) throw new Error('Threads unavailable');
  const store = await openStore({ indexedDB: env.indexedDB, name: 'pentacle-thread-drafts-v1' });
  if (boundary.current().scope !== namespace || boundary.current().connectionGeneration !== initial.connectionGeneration) {
    store.close(); throw new Error('Threads unavailable');
  }
  let disposed = false, view, session, lastShow = null, selectedReady = Promise.resolve(), activeComposer = null;
  let factsShowEpoch = 0, factsAcceptedShow = null, scopeLost = false;
  let filingShowEpoch = 0, filingBindingTicket = 0, filingBinding = null;
  let sends = new Map();
  let refreshTimer = null, refreshEpoch = 0;
  let selectionLead = null, selectionRecord = false, selectionObserved = false, selectionLocked = false, preparationTail = Promise.resolve();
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
  let foregroundReads = 0;
  function enableOpening(result) {
    opening.enable(result.start_protocol === 'composite_v2', result.media_protocol === 'thread_media_v1',
      result.chat_spawn === true);
  }
  async function loadList() {
    // A background read must never supersede a newly created thread's lookup.
    foregroundReads++;
    try { await session.loadList({ onAccepted: enableOpening }); }
    finally { foregroundReads--; }
  }
  function refreshRecent(epoch) {
    const current = () => !disposed && epoch === refreshEpoch && !boundary.current().threadId
      && boundary.current().scope === namespace;
    if (!current()) return;
    const visible = () => current() && !foregroundReads && !host.ownerDocument.hidden;
    const read = visible() ? session.loadList({ passive: true, isCurrent: visible, onAccepted: enableOpening }) : Promise.resolve();
    void read.finally(() => {
      if (current()) refreshTimer = env.setTimeout(() => refreshRecent(epoch), 5000);
    });
  }
  function scheduleRefresh(threadId, epoch) {
    if (disposed || epoch !== refreshEpoch || boundary.current().threadId !== threadId) return;
    refreshTimer = env.setTimeout(async () => {
      refreshTimer = null;
      if (disposed || epoch !== refreshEpoch || boundary.current().threadId !== threadId) return;
      try {
        // The manual-change composer already rechecks show in its serialized
        // status refresh. Reuse that reading while it still owns the route.
        const refreshed = await session.refreshLatest({ refreshShow: native, refreshFiling: !change || selectionLocked });
        if (disposed || epoch !== refreshEpoch || refreshed === false) return;
        await activeComposer?.refreshStatuses?.();
      } catch (_) {} finally { scheduleRefresh(threadId, epoch); }
    }, 5000);
  }
  function revokeHistory(threadId) {
    stopRefresh(); selectionLocked = true; lastShow = null; sends = new Map();
    factsShowEpoch++; factsAcceptedShow = null;
    boundary.select(null);
    if (native) onBinding?.(threadId, null);
    session.denySelection(threadId);
    onRevoke?.(threadId);
  }
  function loseScope() {
    if (disposed || scopeLost) return;
    scopeLost = true;
    stopRefresh(); selectionLocked = true; lastShow = null; sends = new Map();
    factsShowEpoch++; factsAcceptedShow = null;
    boundary.invalidate();
    session?.clear();
    onScopeLost();
  }
  async function checkScope(detached = false) {
    const value = await cc.threadScopeGet();
    if ((!detached && disposed) || !value || value.namespace !== namespace || value.connectionGeneration !== initial.connectionGeneration
      || (!detached && (boundary.current().scope !== namespace || boundary.current().connectionGeneration !== initial.connectionGeneration))) {
      loseScope();
      throw new Error('Thread scope unavailable');
    }
  }
  // Blob and transcription calls use the Web bridge, which can change accounts.
  const scoped = name => async payload => {
    await checkScope();
    const result = await cc[name](payload);
    await checkScope();
    return result;
  };
  const media = {chatUploadBlob: scoped('chatUploadBlob'), chatTranscribeBlob: scoped('chatTranscribeBlob')};
  const fetchBlob = scoped('chatFetchBlob');
  const images = createImageAttachments(fetchBlob);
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
  const chat = createThreadChat({ namespace, store: scopedStore, cc });
  let native = false, change = null;
  const currentChange = () => change && leadChange(boundary.current().threadId, change);
  async function startChat(choice) {
    try {
      const receipt = await chat.start(choice);
      await loadList();
      if (disposed || !session.snapshot().list.some(row => row.id === receipt.id)) throw new Error();
      await receipt.complete();
      if (!disposed) view.open(receipt.id);
      return { ok: true };
    } catch {
      return { ok: false, error: 'Thread start unconfirmed. Retry with the same selection.' };
    }
  }
  const opening = threadOpeningView({ doc: host.ownerDocument, env, cc, media, namespace,
    store: scopedStore, checkScope, onNew: () => onNavigate?.(null, startChat), async refresh(openId) {
      await loadList();
      if (!disposed && openId && !boundary.current().threadId) view.open(openId);
    } });
  function assertConnection() {
    const connection = cc.webConnectionState?.();
    if (disposed || boundary.current().scope !== namespace || boundary.current().connectionGeneration !== initial.connectionGeneration
      || (connection && (!connection.open || String(connection.epoch) !== initial.connectionGeneration))) {
      loseScope(); throw new Error('Thread scope unavailable');
    }
  }
  const request = async (payload, passive = false, filingOnly = false) => {
    const started = boundary.current();
    const showRequest = payload.type === 'thread_ledger.thread.show';
    const factsTicket = showRequest && !filingOnly ? ++factsShowEpoch : null;
    const filingTicket = showRequest ? ++filingShowEpoch : null;
    try {
      if (payload.type === 'thread_ledger.thread.list') {
        const reply = await cc.threadList(namespace, payload.view, ...(passive ? ['refresh'] : []));
        assertConnection(); return reply;
      }
      if (payload.type === 'thread_ledger.thread.show') {
        const selection = boundary.current();
        const result = await cc.threadShow(namespace, payload.thread_id, 'composite_v2', ...(filingOnly ? ['refresh'] : []));
        assertConnection();
        if (readDenied(result)) throw result;
        const decoded = decodeThreadShow(result, payload.thread_id);
        const now = boundary.current();
        const selected = now.threadId === payload.thread_id && now.selectionGeneration === selection.selectionGeneration;
        if (!disposed && selectionObserved && selected && filingTicket >= filingBindingTicket
          && ((result?.type === 'thread_ledger.thread.show.ok' && result.thread_id === payload.thread_id && result.state === 'unregistered')
            || decoded?.merged_into || (decoded && decoded.canonical_thread_id !== payload.thread_id))) {
          revokeHistory(payload.thread_id);
          return result;
        }
        const signature = filingBindingKey(decoded);
        if (selected) {
          if (filingTicket < filingBindingTicket && signature !== filingBinding) throw new Error('Thread binding changed');
          if (filingTicket >= filingBindingTicket) {
            if (filingBinding !== null && signature !== filingBinding) session.invalidateFiling(payload.thread_id);
            filingBinding = signature; filingBindingTicket = filingTicket;
          }
        }
        // Ledger filing refresh uses the authorized contextual read without
        // changing the composer's captured send capability or detail facts.
        if (filingOnly) return result;
        const binding = await chat.resolve(payload.thread_id, result);
        const current = boundary.current();
        if (!disposed && current.threadId === payload.thread_id && current.selectionGeneration === selection.selectionGeneration
          && !(factsAcceptedShow && factsAcceptedShow.ticket > factsTicket)) {
          if (filingTicket < filingBindingTicket && signature !== filingBinding) throw new Error('Thread binding changed');
          const eligible = boundary.applyShow(result), { lead, record } = boundary.current();
          if (factsTicket === factsShowEpoch) {
            const prior = factsAcceptedShow?.reply;
            if (prior && (prior.append_protocol !== result.append_protocol
              || prior.lead?.stream_id !== result.lead?.stream_id || prior.lead?.generation !== result.lead?.generation
              || prior.chat?.stream_id !== result.chat?.stream_id || prior.chat?.generation !== result.chat?.generation
              || prior.append_target?.stream_id !== result.append_target?.stream_id
              || prior.append_target?.generation !== result.append_target?.generation)) session.invalidateDetailFacts();
            factsAcceptedShow = decoded ? { reply: result, ticket: factsTicket } : null;
          }
          // Only a fresh, authorized ledger route can retire the native face.
          // Once shown, pin that lead even for V2, whose append target is null.
          const switchRoute = !change && eligible && binding.change && (native || !selectionObserved)
            && leadChange(payload.thread_id, binding.change);
          if (switchRoute) {
            change = binding.change;
            native = false; selectionLocked = false; selectionObserved = false;
            onBinding?.(payload.thread_id, null);
          }
          if (change && (!currentChange() || change.lead.stream_id !== binding.change?.lead.stream_id
            || change.lead.generation !== binding.change?.lead.generation
            || change.prior.stream_id !== binding.change?.prior.stream_id
            || change.prior.generation !== binding.change?.prior.generation)) selectionLocked = true;
          if (!selectionObserved) {
            selectionObserved = true;
            selectionRecord = record;
            if (lead) selectionLead = { ...lead };
          }
          if (!eligible || record !== selectionRecord || (!record && (!lead || !selectionLead
            || selectionLead.stream_id !== lead.stream_id || selectionLead.generation !== lead.generation))) selectionLocked = true;
          lastShow = result;
          if (switchRoute) activeComposer?.reveal();
          if (!change) native ||= binding.native || !!binding.change;
          if (native) {
            selectionLocked = true;
            onBinding?.(payload.thread_id, binding.chat, result.promise_receipts);
          }
        }
        return result;
      }
      if (payload.type === 'thread_ledger.timeline') {
        const result = await cc.threadTimeline(namespace, payload.thread, payload.after_key || null);
        if (readDenied(result)) throw result;
        return result;
      }
      throw new Error('Unsupported thread read');
    } catch (error) {
      const now = boundary.current();
      const superseded = started.threadId !== now.threadId || started.selectionGeneration !== now.selectionGeneration;
      // An earlier contextual read may finish after a newer authorized show.
      // Its result must not revoke the newer read's facts or selection.
      const olderShow = factsTicket !== null && factsAcceptedShow?.ticket > factsTicket;
      if (!disposed && !superseded && !olderShow && (filingTicket === null || filingTicket >= filingBindingTicket)) {
        if (factsTicket !== null && factsTicket === factsShowEpoch) {
          factsAcceptedShow = null; session.invalidateDetailFacts();
        }
        if (readDenied(error) && now.threadId && (payload.thread_id ?? payload.thread) === now.threadId)
          revokeHistory(now.threadId);
        let currentScope = null;
        try { currentScope = await cc.threadScopeGet(); } catch (_) {}
        if (!currentScope || currentScope.namespace !== namespace
          || currentScope.connectionGeneration !== initial.connectionGeneration) loseScope();
      }
      throw error;
    }
  };
  function refresh(state, { filingOnly = false } = {}) {
    if (disposed || !view) return;
    if (!state.selected && boundary.current().threadId) { boundary.select(null); lastShow = null; }
    const rows = state.list.slice();
    // Only the detail face can use this placeholder. It never enters the
    // browser, destination list or outbox, and show still owns authority.
    if (state.selected && !rows.some(row => row.id === state.selected)) {
      rows.push({ id: state.selected, title: '' });
    }
    const hue = state.context?.hue || 'neutral';
    const canvasHue = state.selected ? onFiling?.(state.selected, hue) ?? hue : 'neutral';
    view.update(rows.map(row => row.id !== state.selected ? row : {
      ...row, ...(state.context || {}), title: state.context?.title || (state.error ? 'Thread unavailable' : row.title),
      ...(state.error && !state.context ? { subtitle: '', lane: '' } : {}),
      hue: canvasHue, canvasHue,
      linkedFrom: state.context && lastShow?.linked_from,
      canLink: state.context && selectionRecord && opening.canLink(),
      history: withThreadSends(threadChatEntries(state.history), sends), historyError: !!state.error,
      historyRevoked: state.denied, hasOlder: state.started && state.nextKey !== null, loadingOlder: state.loading,
    }), { filingOnly });
  }
  session = createFixtureReadAdapter({ request, onChange: refresh, getInventory, filings: filingsFor?.(initial), factsCurrent(reply, threadId) {
    const current = boundary.current();
    const connection = cc.webConnectionState?.();
    return !disposed && factsAcceptedShow?.reply === reply && current.threadId === threadId && current.scope === namespace
      && (!connection || (connection.open && String(connection.epoch) === initial.connectionGeneration))
      && current.connectionGeneration === initial.connectionGeneration;
  } });
  function mountComposer(hostNode, thread) {
    let closed = false, composer = null;
    const threadId = thread.id, ready = selectedReady;
    const refreshHistory = () => { void session.refreshLatest(); };
    let started = false;
    const activate = async () => {
      if (started) return;
      if (closed || disposed || boundary.current().threadId !== threadId) return;
      if (native) { hostNode.hidden = true; return; }
      started = true;
      hostNode.hidden = false;
      const readCurrent = boundary.captureRead();
      let writeCapability = null;
      try { if (!selectionLocked) writeCapability = boundary.capture(); } catch (_) {}
      const outbox = createThreadOutbox({ store: scopedStore, scope: namespace, clientId: 'web-profile' });
      const canWrite = (capability, intent) => !selectionLocked && capability?.isCurrent(intent) === true
        && (!change || !!currentChange());
      const actions = createThreadActions({ outbox, isCurrent: intent => canWrite(writeCapability, intent),
        captureWrite: () => { const captured = writeCapability; return intent => canWrite(captured, intent); },
        isCurrentRead: readCurrent, allowDetachedReceipts: true, nextId: () => env.crypto.randomUUID(),
        online: () => env.navigator?.onLine !== false,
        transport(prefix, payload) {
          const { thread_id, original_request_id, request_id } = payload;
          switch (prefix) {
            case 'thread_ledger.thread.append.v1':
            case 'thread_ledger.thread.append.v2': return cc.threadAppend(namespace, payload);
            case 'thread_ledger.thread.append.status': return cc.threadStatus(namespace, thread_id, original_request_id, request_id);
            case 'thread_ledger.thread.append.status.v2': return cc.threadStatusV2(namespace, thread_id, original_request_id, request_id);
            case 'thread_ledger.thread.pending.v2': return cc.threadPending(namespace, thread_id, request_id, payload.after_key);
            default: throw new Error('Unsupported thread command');
          }
        } });
      const selectedState = session.snapshot();
      const composerThread = selectedState.error && !selectedState.context ? { ...thread, title: 'Thread unavailable' } : thread;
      const mounted = await mountThreadComposer(hostNode, { thread: composerThread, outbox, draftQueue, actions, env,
        leadChange: change ? currentChange : null,
        recordEnabled: selectionRecord, cc: media, mediaEnabled: selectionRecord && lastShow?.media_protocol === 'thread_media_v1',
        closedRevision: closedRevision(lastShow, threadId), destinations: selectedState.list,
        pendingEnabled: selectionRecord || (selectedState.context && lastShow?.pending_protocol === 'composite_v2'),
        onSends(next) {
          if (closed || disposed || !readCurrent()) return;
          if (sends.size === next.size && [...next].every(([id, turn]) => {
            const prior = sends.get(id);
            return prior && prior.local === turn.local && prior.sendState === turn.sendState
              && prior.receiptCaption === turn.receiptCaption && prior.optimisticId === turn.optimisticId;
          })) return;
          sends = next;
          refresh(session.snapshot());
        },
        onReply: refreshHistory, onSaved: refreshHistory,
        isCurrent: () => canWrite(writeCapability), isCurrentRead: readCurrent, acquirePreparation,
        getShow: async () => {
          if (!readCurrent() || selectionLocked) throw new Error('Thread unavailable');
          try {
            await session.readShow(threadId);
          } catch (error) {
            if (change) writeCapability = null;
            throw error;
          }
          if (!readCurrent()) throw new Error('Thread unavailable');
          if (selectionLocked) {
            writeCapability = null; throw new Error('Thread destination changed. Reselect the thread.');
          }
          try { writeCapability = boundary.capture(); } catch (_) { writeCapability = null; }
          if (!writeCapability?.isCurrent() || !lastShow) throw new Error('Thread unavailable');
          return lastShow;
        },
        makeIntent: (id, input, show, decision, media, requestId) => {
          const intent = { thread_id: id, request_id: requestId || env.crypto.randomUUID(), input, ...media, ...(decision && {closed_decision: decision}) };
          return selectionRecord ? threadRecordAppend(intent) : { ...intent, expected_lead: { ...show.append_target } };
        } });
      if (closed || disposed || !readCurrent()) { actions.invalidate(); await mounted.dispose(); }
      else {
        composer = { async dispose() { actions.invalidate(); await mounted.dispose(); },
          async refreshStatuses() { await mounted.refreshStatuses(); } };
        if (host.ownerDocument.activeElement === host.ownerDocument.body && !host.closest('[hidden]'))
          hostNode.querySelector('[data-next-message]')?.focus();
      }
    };
    const reveal = () => void ready.then(activate).catch(() => {
      if (!closed && !disposed) hostNode.textContent = 'Thread draft unavailable.';
    });
    reveal();
    const control = { reveal, async dispose() { closed = true; if (activeComposer === control) activeComposer = null; await composer?.dispose(); },
      async refreshStatuses() { await composer?.refreshStatuses?.(); } };
    activeComposer = control; return control;
  }
  const markers = promiseMarkers(cc, env);
  view = mountThreads(host, { icons, switchFrom, onFullScreen, onNavigate, onSwitch, attachTranscriptScroll, onClose, opening: opening.node, onLink: opening.setSource, renderHistory(node, entries) {
      renderThreadHistory(node, entries, transcriptView, { chat: true });
      hydrateDesignPreviews(node, fetchBlob);
      images.hydrate(node);
      markers.showHistory(node, 'thread', boundary.current().threadId, entries);
    },
    mountDraftComposer: mountComposer, composerNote: '', onOlder: () => { void session.loadOlder(); },
    onOrder(order) {
      stopRefresh();
      if (order === 'recent') refreshRecent(refreshEpoch);
    },
    onSelect(id) {
      stopRefresh(); markers.clear(); sends = new Map(); native = false; change = null;
      selectionLead = null; selectionRecord = false; selectionObserved = false; selectionLocked = false; preparationTail = Promise.resolve();
      factsShowEpoch++; factsAcceptedShow = null;
      filingBinding = null; filingBindingTicket = ++filingShowEpoch;
      boundary.select(id); lastShow = null;
      if (!id) { session.deselect(); selectedReady = Promise.resolve(); return; }
      const epoch = refreshEpoch;
      selectedReady = Promise.resolve().then(() => session.select(id)).finally(() => scheduleRefresh(id, epoch));
    } });
  const unsubscribeInventory = subscribeInventory(() => {
    if (disposed) return;
    const current = boundary.current();
    const connection = cc.webConnectionState?.();
    if (current.scope !== namespace || current.connectionGeneration !== initial.connectionGeneration
      || (connection && (!connection.open || String(connection.epoch) !== initial.connectionGeneration))) {
      loseScope(); return;
    }
    session.refreshInventory({ invalidateFacts: !getInventory().inventoryCurrent });
  });
  function refreshOnFocus() {
    if (!disposed && !host.ownerDocument.hidden && boundary.current().threadId) void session.refreshFiling().catch(() => {});
  }
  host.ownerDocument.addEventListener('visibilitychange', refreshOnFocus);
  host.ownerDocument.defaultView?.addEventListener('focus', refreshOnFocus);
  await loadList();
  if (!disposed && initialThreadId && !boundary.current().threadId && !session.snapshot().error) {
    refresh({ ...session.snapshot(), selected: initialThreadId });
    view.open(initialThreadId);
  }
  void opening.restore().then(() => { if (boundary.current().threadId) refresh(session.snapshot()); });
  return { invalidateFiling: id => session.invalidateFiling(id), destroy() {
    if (disposed) return; disposed = true; unsubscribeInventory(); stopRefresh(); markers.clear(); opening.dispose(); boundary.invalidate();
    host.ownerDocument.removeEventListener('visibilitychange', refreshOnFocus);
    host.ownerDocument.defaultView?.removeEventListener('focus', refreshOnFocus);
    session.destroy();
    const cleanup = view.destroy();
    return Promise.resolve(cleanup).catch(() => {}).then(() => draftQueue.close()).finally(() => store.close());
  } };
}
module.exports = { mountThreadPanel };
