'use strict';

const lazy = require('../chat_events_lazy');
const { PENTACLE_PER_STREAM_MAX_EVENTS } = require('../../pentacle-chat-core/src/services/pentacleEventLimit.ts');

const FIRST_ROWS = 120;
const PAGE_ROWS = 48;
// An origin refresh walks every retained row, so a burst of changes shares one.
const ORIGIN_REFRESH_MS = 5000;

// A preview-only fallback row or an answered question is not conversation history.
function hasRows(detail, selectAll) {
  const ordinary = candidate => (candidate?.transcriptItems || []).some(item =>
    !String(item?.id || '').startsWith('fallback:') && item?.eventCase !== 'agent-question-answer');
  if (ordinary(detail)) return true;
  return detail?.remainingCount > 0 && ordinary(selectAll());
}

// New rows below the previous newest one. While the reader is further up, the
// window grows by this much so the rows on screen do not slide away.
function newTailRows(items, previousTail) {
  if (!previousTail) return 0;
  const index = (items || []).findIndex(item => item?.id === previousTail);
  return index < 0 ? 0 : items.length - 1 - index;
}

// History for the chats on screen, under the current web's rules: the shared
// store keeps a focused stream's events, a load starts once connected, a failed
// or incomplete load retries on a bounded backoff, and older pages come on request.
function createChatHistory({ cc, store, onChange, logger = console, setTimer, primary = () => null, onOriginsChanged = () => {} }) {
  const state = { connected: false, eventsLoadedFor: new Set(), historyLoads: {}, historyPaging: {} };
  let focused = [];
  let originStream = null, originGeneration = null, originEpoch = 0, refreshNeeded = false, originJob = null;
  let originStartedAt = -Infinity, originWaiting = false;
  function primaryCurrent() {
    const session = primary();
    return state.connected && session?.stream_id && focused.includes(session.stream_id) ? session : null;
  }
  function currentOrigin(id, ticket) {
    const session = primaryCurrent();
    return ticket === originEpoch && session?.stream_id === id && (session.session_generation ?? null) === originGeneration;
  }
  function acceptOrigins(id, reply, ticket) {
    if (!currentOrigin(id, ticket)) return;
    const evidence = reply?.complete === true && reply.stream_id === id && Array.isArray(reply.originEvents) ? reply.originEvents : null;
    store.replaceThreadOrigins?.(id, evidence);
    onOriginsChanged(id, evidence);
  }
  function originOptions(id) {
    const ticket = originEpoch;
    return currentOrigin(id, ticket) ? { includeThreadOrigins: true, onPage: (stream, reply) => acceptOrigins(stream, reply, ticket) } : {};
  }
  function clearOrigins(id) {
    if (!id) return;
    store.replaceThreadOrigins?.(id, null); onOriginsChanged(id, null);
  }
  function syncPrimary() {
    const session = primaryCurrent(), id = session?.stream_id ?? null, generation = session?.session_generation ?? null;
    if (id === originStream && generation === originGeneration) return;
    const previous = originStream;
    originStream = id; originGeneration = generation; originEpoch++; refreshNeeded = false;
    clearOrigins(previous);
    if (id && (id === previous || retainedEvents(id).length > lazy.HISTORY_PAGE_EVENTS)) { refreshNeeded = true; runOriginRefresh(); }
  }
  const retainedEvents = id => store.getState?.()?.eventBucketsByStream?.[id]?.events || [];
  function runOriginRefresh() {
    if (originJob || originWaiting || !refreshNeeded || !originStream) return;
    const wait = originStartedAt + ORIGIN_REFRESH_MS - Date.now();
    if (wait > 0) {
      originWaiting = true;
      (setTimer || setTimeout)(() => { originWaiting = false; runOriginRefresh(); }, wait);
      return;
    }
    originStartedAt = Date.now();
    const id = originStream, ticket = originEpoch;
    refreshNeeded = false;
    const sequences = retainedEvents(id).map(event => event.daemon_seq).filter(Number.isSafeInteger);
    const oldest = sequences.length ? Math.min(...sequences) : null;
    let before;
    originJob = (async () => {
      const evidence = [];
      do {
        if (!currentOrigin(id, ticket)) return;
        const reply = await cc.requestStreamEvents({ streamId: id, limit: lazy.HISTORY_PAGE_EVENTS,
          ...(Number.isSafeInteger(before) && { beforeDaemonSeq: before }), includeThreadOrigins: true, originsOnly: true });
        if (!currentOrigin(id, ticket)) return;
        if (!reply?.ok || reply.complete !== true || !Array.isArray(reply.originEvents) || reply.stream_id !== id) { clearOrigins(id); return; }
        evidence.push(...reply.originEvents);
        const next = reply.nextBeforeDaemonSeq;
        if (oldest == null || reply.exhausted || !Number.isSafeInteger(next) || next <= oldest || next >= before) {
          acceptOrigins(id, { complete: true, stream_id: id, originEvents: evidence }, ticket);
          return;
        }
        before = next;
      } while (currentOrigin(id, ticket));
    })().catch(() => { if (currentOrigin(id, ticket)) clearOrigins(id); }).finally(() => {
      originJob = null;
      if (refreshNeeded) runOriginRefresh();
    });
  }
  function invalidateOrigins(id = originStream) {
    if (!id || id !== originStream) return;
    originEpoch++; clearOrigins(id);
    if (primaryCurrent()?.stream_id === id) { refreshNeeded = true; runOriginRefresh(); }
  }
  const select = (id, visibleCount) => store.selectSessionDetail(id, { visibleCount, includeDraft: false });
  const held = id => hasRows(select(id, FIRST_ROWS), () => select(id, 'all'));
  const forget = id => {
    // Older rows may be gone too, so the way back to them starts from the fresh read.
    delete state.historyPaging[id];
    if (state.historyLoads[id]?.status === 'loading') return;
    state.eventsLoadedFor.delete(id);
    delete state.historyLoads[id];
  };

  function restart() {
    state.eventsLoadedFor.clear();
    state.historyLoads = {};
    for (const id of focused) ensure(id);
  }

  function ensure(id) {
    if (!id || !state.connected) return;
    lazy.ensureChatEventsLoaded(state, id, cc, logger, { onChange, ...originOptions(id) });
    const load = state.historyLoads[id];
    if (!load || load.status === 'loading' || load.settled) return;
    const rows = held(id);
    if (load.status === 'loaded' && (rows || load.completeEmpty)) { load.settled = true; return; }
    lazy.scheduleHistoryRetry(state, id, cc, logger, {
      hasRows: rows, onChange, setTimer, ...originOptions(id),
      stillNeeded: stream => focused.includes(stream) && (state.historyLoads[stream]?.status === 'error' || !held(stream)),
    });
  }

  const oldest = id => {
    const events = store.getState?.()?.eventBucketsByStream?.[id]?.events || [];
    return events.reduce((edge, event) => Number.isFinite(event.daemon_seq) && (edge === null || event.daemon_seq < edge)
      ? event.daemon_seq : edge, null);
  };
  const retainedGap = id => {
    const edge = oldest(id), cursor = state.historyPaging[id]?.cursor;
    return Number.isFinite(edge) && Number.isFinite(cursor) && edge > cursor ? edge : null;
  };

  return {
    // The chats on screen. A stream that leaves may lose its events to other
    // traffic, so one that comes back is read again.
    focus(ids) {
      const next = [...new Set(ids.filter(Boolean))];
      const changed = next.length !== focused.length || next.some((id, index) => id !== focused[index]);
      if (changed) {
        for (const id of next) if (!focused.includes(id)) forget(id);
        focused = next;
        syncPrimary();
        store.setFocusedChatStreams?.(next);
      }
      syncPrimary();
      for (const id of next) ensure(id);
    },
    // A new connection may have missed events, so every load starts over.
    setConnected(connected) {
      if (state.connected === !!connected) return;
      state.connected = !!connected;
      syncPrimary();
      restart();
    },
    // The daemon reconnected without the page ever seeing it go away (its
    // restart grace hides the disconnect), so the open chats are read again.
    reconnected() {
      if (state.connected) {
        originEpoch++; clearOrigins(originStream);
        refreshNeeded = !!originStream && retainedEvents(originStream).length > lazy.HISTORY_PAGE_EVENTS;
        restart(); runOriginRefresh();
      }
    },
    invalidateOrigins,
    retry(id) {
      if (!id || !state.connected) return;
      lazy.ensureChatEventsLoaded(state, id, cc, logger, { retry: true, onChange, ...originOptions(id) });
    },
    status(id) {
      if (state.connected && (state.historyLoads[id]?.settled || state.historyLoads[id]?.completeEmpty)) return { message: '', retry: false };
      const rows = held(id);
      const status = lazy.chatHistoryStatus({ connected: state.connected, load: state.historyLoads[id], hasRows: rows, hasRendered: true });
      return rows && !status.retry ? { message: '', retry: false } : status;
    },
    hasOlder: id => !!retainedGap(id) || lazy.historyHasOlder(state, id),
    loadingOlder: id => !!state.historyPaging[id]?.loading,
    canFill: id => state.connected && state.historyLoads[id]?.status === 'loaded',
    retained: id => ({ oldest: oldest(id), count: store.getState?.()?.eventBucketsByStream?.[id]?.events?.length || 0 }),
    loadOlder: (id, hasNewRows, stillWanted) => lazy.requestOlderHistory(state, id, cc, logger, {
      onChange, hasNewRows, ...originOptions(id), beforeDaemonSeq: retainedGap(id), expand: stream => store.setHistoryExpanded?.(stream),
      stillWanted: stream => focused.includes(stream) && (!stillWanted || stillWanted(stream)),
    }),
    loadOlderPage(id, stillWanted) {
      const events = store.getState?.()?.eventBucketsByStream?.[id]?.events || [];
      const room = Math.max(0, PENTACLE_PER_STREAM_MAX_EVENTS - events.length);
      if (!room) return Promise.resolve({ ok: false, full: true });
      return lazy.requestOlderHistory(state, id, cc, logger, {
        onChange, ...originOptions(id), singlePage: true, limit: room, beforeDaemonSeq: retainedGap(id),
        stillWanted: stream => focused.includes(stream) && (!stillWanted || stillWanted(stream)),
      });
    },
  };
}

module.exports = { FIRST_ROWS, PAGE_ROWS, PENTACLE_PER_STREAM_MAX_EVENTS, hasRows, newTailRows, createChatHistory };
