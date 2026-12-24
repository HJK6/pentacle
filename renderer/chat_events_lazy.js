'use strict';

// Per-stream lazy-load helpers for chat-stream events.
//
// The hello snapshot ships no events under events_mode:'summary'; chat-view
// slots fetch their stream's recent ring on demand via this module. The
// daemon's request_stream_events RPC is bridged into the renderer through
// `window.cc.requestStreamEvents`; on success the host client
// merges the ring into its own buffer and re-emits a snapshot payload that
// re-enters applyChatStreamPayload, repopulating `state.chatStream.events`.

// A lane's closed chat is read at its exact generation (stream_id alone is refused by the
// daemon). Only the lane-history slot passes `options.generation`; every other read of the
// same stream id omits it.
const INITIAL_HISTORY_EVENTS = 64;

function generationOf(options) {
  return { ...(options?.generation && { generation: String(options.generation) }),
    ...(options?.includeThreadOrigins === true && { includeThreadOrigins: true }) };
}

function ensureChatEventsLoaded(streamState, streamId, cc, logger = console, options = {}) {
  const id = String(streamId || '');
  if (!id || !streamState?.eventsLoadedFor || !streamState.connected) return false;
  if (!cc || typeof cc.requestStreamEvents !== 'function') return false;
  const loads = streamState.historyLoads || (streamState.historyLoads = {});
  // An explicit retry re-requests any settled load, including a zero-row one.
  if (options.retry && loads[id] && loads[id].status !== 'loading') streamState.eventsLoadedFor.delete(id);
  if (streamState.eventsLoadedFor.has(id)) return false;
  if (loads[id]?.status === 'error' && !options.retry) return false;
  const request = { status: 'loading', error: '', attempt: options.attempt || 0 };
  loads[id] = request;
  streamState.eventsLoadedFor.add(id);
  const complete = (reply) => {
    // Disconnect/retry replaces this identity. An older result cannot finish a new request.
    if (!streamState.connected || streamState.historyLoads?.[id] !== request) return;
    // An empty answer that the daemon limited brought nothing and says nothing: ask again.
    const limited = reply?.historyLimited && !reply.received;
    if (!reply || reply.ok === false || limited) {
      request.status = 'error';
      request.error = limited ? 'history_limited' : String(reply?.error || 'History request failed');
      streamState.eventsLoadedFor.delete(id);
      logger.warn?.('[ChatStream] requestStreamEvents failed:', id, request.error);
    } else {
      request.status = 'loaded';
      request.completeEmpty = reply.complete === true && reply.received === 0;
      recordInitialPaging(streamState, id, reply);
      options.onPage?.(id, reply);
    }
    options.onChange?.(id);
  };
  try {
    Promise.resolve(cc.requestStreamEvents({ streamId: id, limit: INITIAL_HISTORY_EVENTS, ...generationOf(options) }))
      .then(complete, error => complete({ ok: false, error: error?.message || error }));
  } catch (error) {
    complete({ ok: false, error: error?.message || error });
  }
  return true;
}

// The daemon serves history newest-first in bounded windows; older persisted
// rows stay reachable only by paging backwards with beforeDaemonSeq. A page is
// 64 events (8 daemon pages), the most the host asks for at once.
const HISTORY_PAGE_EVENTS = 64;

// Seed the older-history cursor from the newest-window load. A window shorter
// than the requested initial window means the stream has nothing older. Refetches keep an existing
// cursor, which may be deeper: the store still holds those older rows. A seed
// that found nothing older before any page was read is replaced, so an empty
// first reply cannot hide a boundary a retry finds; so is one without a cursor.
function recordInitialPaging(streamState, id, reply) {
  const paging = streamState.historyPaging || (streamState.historyPaging = {});
  const current = paging[id];
  if (current && current.cursor !== null && (!current.exhausted || current.paged || current.loading)) return;
  const received = Number.isFinite(reply?.received) ? reply.received : null;
  const cursor = Number.isFinite(reply?.nextBeforeDaemonSeq) ? reply.nextBeforeDaemonSeq : null;
  paging[id] = {
    cursor,
    exhausted: !reply?.historyLimited && (cursor === null || (received !== null && received < INITIAL_HISTORY_EVENTS)),
    loading: false,
    paged: false,
  };
}

function historyHasOlder(streamState, streamId) {
  const paging = streamState?.historyPaging?.[String(streamId || '')];
  return !!paging && !paging.exhausted;
}

// Fetch older daemon pages until `hasNewRows()` reports a revealed message row or
// the stream is exhausted. `expand(streamId)` lifts the store's per-stream cap
// before the first page so the older rows are kept. The walk stops once
// `stillWanted(streamId)` says the reader left, the connection drops, or a fresh
// read replaced this paging.
async function requestOlderHistory(streamState, streamId, cc, logger = console, options = {}) {
  const id = String(streamId || '');
  const paging = streamState?.historyPaging?.[id];
  if (!paging || (paging.exhausted && !Number.isFinite(options.beforeDaemonSeq)) || paging.loading || !streamState.connected) return;
  const current = () => streamState.connected && streamState.historyPaging?.[id] === paging
    && (typeof options.stillWanted !== 'function' || options.stillWanted(id));
  paging.loading = true;
  options.onChange?.(id);
  options.expand?.(id);
  try {
    while (!paging.exhausted || Number.isFinite(options.beforeDaemonSeq)) {
      const before = Number.isFinite(options.beforeDaemonSeq) ? options.beforeDaemonSeq : paging.cursor;
      const reply = await cc.requestStreamEvents({
        streamId: id, beforeDaemonSeq: before, limit: Math.min(HISTORY_PAGE_EVENTS, options.limit || HISTORY_PAGE_EVENTS), ...generationOf(options),
      });
      if (!current()) return;
      if (!reply || reply.ok === false) {
        logger.warn?.('[ChatStream] older history failed:', id, reply?.error);
        return { ok: false };
      }
      options.onPage?.(id, reply);
      if (!current()) return;
      paging.paged = true;
      const next = Number.isFinite(reply.nextBeforeDaemonSeq) ? reply.nextBeforeDaemonSeq : null;
      // Preserve the earliest known boundary even at the true start. A page of an open gap does
      // not say where the older pages begin when nothing has said it yet.
      if (next !== null && (paging.cursor === null ? !Number.isFinite(options.beforeDaemonSeq) : next < paging.cursor)) paging.cursor = next;
      if (reply.historyLimited) return options.singlePage ? { ok: false } : undefined;
      if (next === null || reply.exhausted) paging.exhausted = true;
      else if (!Number.isFinite(options.beforeDaemonSeq) || next <= paging.cursor) paging.exhausted = false;
      if (options.singlePage) return { ok: true, before, next, received: reply.received || 0 };
      // A gap above the cursor that is still open goes on first, below this page.
      const place = options.gapPlace?.();
      options.beforeDaemonSeq = Number.isFinite(place) && place < before ? place : undefined;
      if (options.hasNewRows?.()) return;
    }
  } finally {
    paging.loading = false;
    options.onChange?.(id);
  }
}

// A load that failed, or that completed while the store still holds no rows
// for the stream, is not final: the view would otherwise show only durable
// answered-question rows as if they were the conversation. Render-driven calls
// above keep the explicit-retry contract; this timer-driven retry is bounded.
const HISTORY_RETRY_DELAYS_MS = Object.freeze([1000, 2000, 4000, 8000, 16000]);

function historyLoadIncomplete(load, hasRows) {
  return !!load && (load.status === 'error' || (load.status === 'loaded' && !hasRows));
}

// Retries of one failed load form a lineage (the first failed load and the loads its retries
// create). A pending retry is owned by its slot kind, lane generation and slot instance, so an ordinary slot's
// retry never suppresses a lane-history slot's retry of the same stream id, and either kind's
// retry may replace the shared load without cancelling its sibling's.
function scheduleHistoryRetry(streamState, streamId, cc, logger = console, options = {}) {
  const id = String(streamId || '');
  const load = streamState?.historyLoads?.[id];
  const lineage = load ? (load.lineage || load) : null;
  // `options.owner` names the scheduling slot instance; default: the lane generation, else the ordinary owner.
  const owner = options.owner !== undefined ? String(options.owner) : options.generation ? String(options.generation) : '';
  if (!id || !streamState.connected || lineage?.retryOwners?.has(owner) || !historyLoadIncomplete(load, options.hasRows)) return false;
  const attempt = load.attempt || 0;
  if (attempt >= HISTORY_RETRY_DELAYS_MS.length) {
    if (!load.exhausted) logger.info?.('[chat.history]', { subsystem: 'chat_history', bug_ref: 'spec_pentacle__web_chat_transcript_collapse_2026_09', streamId: id, event: 'retry_exhausted', attempt });
    load.exhausted = true;
    return false;
  }
  const owners = lineage.retryOwners || (lineage.retryOwners = new Set());
  owners.add(owner);
  logger.info?.('[chat.history]', { subsystem: 'chat_history', bug_ref: 'spec_pentacle__web_chat_transcript_collapse_2026_09', streamId: id, event: 'retry_scheduled', attempt: attempt + 1, delayMs: HISTORY_RETRY_DELAYS_MS[attempt] });
  const setTimer = options.setTimer || setTimeout;
  setTimer(() => {
    owners.delete(owner);
    // The slot may have moved on, rows may have arrived, or a reconnect may
    // have replaced this load; each makes the retry moot. A sibling owner's retry of the
    // same lineage replacing the load does not.
    const current = streamState.historyLoads?.[id];
    if (!current || !streamState.connected || (current !== load && (current.lineage || current) !== lineage)) return;
    if (typeof options.stillNeeded === 'function' && !options.stillNeeded(id)) return;
    ensureChatEventsLoaded(streamState, id, cc, logger, { retry: true, attempt: attempt + 1, onChange: options.onChange, onPage: options.onPage, generation: options.generation, includeThreadOrigins: options.includeThreadOrigins });
    const next = streamState.historyLoads?.[id];
    if (next && next !== load && !next.lineage) next.lineage = lineage;
  }, HISTORY_RETRY_DELAYS_MS[attempt]);
  return true;
}

// The history status stays visible above durable answer groups until rows
// arrive or the bounded retry budget ends. An empty success is distinct from
// a failed request; both exhausted states offer an explicit fresh budget.
function chatHistoryStatus({ connected, load, hasRows, hasRendered }) {
  if (!connected) return { message: 'Reconnecting…', retry: false };
  if (load?.status === 'error') return load.exhausted
    ? { message: 'Messages could not be loaded.', retry: true }
    : { message: 'Loading messages…', retry: false };
  if (load?.status !== 'loaded') return { message: !load?.attempt && hasRows && hasRendered ? 'Syncing messages…' : 'Loading messages…', retry: false };
  if (hasRows) return { message: '', retry: false };
  return load.exhausted
    ? { message: 'No messages yet.', retry: true }
    : { message: 'Loading messages…', retry: false };
}

function refetchEventsForActiveChatSlots(args) {
  // `args.findStreamSession` is injected so this module stays independent
  // of chat_ui_state's module shape; the caller supplies the same lookup
  // it uses elsewhere in the renderer.
  const {
    slots = [],
    slotViewModes = {},
    botSlots = {},
    streamState,
    cc,
    streamHostForHostId,
    findStreamSession,
    generationForSlot,
    logger = console,
    onChange,
  } = args || {};
  if (!streamState) return 0;
  let triggered = 0;
  for (let slot = 0; slot < slots.length; slot++) {
    if (!slots[slot] || botSlots[slot]) continue;
    if (slotViewModes[slot] !== 'chat') continue;
    const session = slots[slot];
    const host = typeof streamHostForHostId === 'function' ? streamHostForHostId(session.hostId) : session.hostId;
    const streamSession = typeof findStreamSession === 'function'
      ? findStreamSession(streamState, session, host)
      : null;
    const streamId = streamSession?.stream_id;
    const generation = typeof generationForSlot === 'function' ? generationForSlot(slot) : undefined;
    if (streamId && ensureChatEventsLoaded(streamState, streamId, cc, logger, { onChange, generation })) {
      triggered += 1;
    }
  }
  return triggered;
}

module.exports = {
  ensureChatEventsLoaded,
  refetchEventsForActiveChatSlots,
  scheduleHistoryRetry,
  chatHistoryStatus,
  HISTORY_RETRY_DELAYS_MS,
  HISTORY_PAGE_EVENTS,
  historyHasOlder,
  requestOlderHistory,
};
