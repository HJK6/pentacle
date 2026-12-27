'use strict';

const lazy = require('../chat_events_lazy');
const { PENTACLE_PER_STREAM_MAX_EVENTS } = require('../../pentacle-chat-core/src/services/pentacleEventLimit.ts');

const FIRST_ROWS = 120;
const PAGE_ROWS = 48;
// An origin refresh walks every retained row, so a burst of changes shares one.
const ORIGIN_REFRESH_MS = 5000;
// After a dropped connection a chat reads a small newest page, and goes further back
// only until it is down at the 8th newest row it held at the drop. Not at the newest one:
// a row that was saved but never sent live can lie just below a row the page holds.
const GAP_FIRST_ROWS = 16;
const GAP_HELD_ROWS = 8;
// Such a row can also lie deeper, so a full newest page follows once the chat has been
// quiet for a moment, at most this often.
const FULL_PAGE_QUIET_MS = 10000;
const FULL_PAGE_EVERY_MS = 10 * 60 * 1000;
// An own message that is taken back leaves a full store a little short of its limit.
const FULL_STORE_SPARE = 16;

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

// The rows a window needs to keep `top` as its first one, wherever new rows came in below it.
function rowsFrom(items, top) {
  const index = top ? (items || []).findIndex(item => item?.id === top) : -1;
  return index < 0 ? 0 : items.length - index;
}

// History for the chats on screen, under the current web's rules: the shared
// store keeps a focused stream's events, a load starts once connected, a failed
// or incomplete load retries on a bounded backoff, and older pages come on request.
function createChatHistory({ cc, store, onChange, logger = console, setTimer, primary = () => null, inUse = () => null,
  onOriginsChanged = () => {}, readerCurrent = () => true, onRefresh = () => {} }) {
  const state = { connected: false, eventsLoadedFor: new Set(), historyLoads: {}, historyPaging: {} };
  let focused = [];
  // gaps: what a chat may have missed since a drop, until the reads have closed it.
  // reads: what its last complete newest page said, and the full page it is still owed.
  const gaps = new Map(), reads = new Map();
  let gapRead = null;
  let originStream = null, originGeneration = null, originEpoch = 0, refreshNeeded = false, originJob = null;
  let originStartedAt = -Infinity, originWaiting = false;
  let order = 0, refreshBefore, refreshTargets;
  // Only a refresh in this reader's current connection can repeat a page.
  // A new connection owns a separate walk, even when the generation matches.
  let readerEpoch = 0;
  // An older window may overlap a newer answer, publication or correction.
  // Fence only those rows so an unrelated older page can still be displayed.
  const acceptedAt = new Map(), deniedAt = new Map(), live = new Map();
  function primaryCurrent() {
    const session = primary();
    return session?.stream_id && focused.includes(session.stream_id) ? session : null;
  }
  function currentOrigin(id, ticket) {
    const session = primaryCurrent();
    return !!id && state.connected && ticket === originEpoch && session?.stream_id === id && (session.session_generation ?? null) === originGeneration;
  }
  function loseOrigins() {
    readerEpoch++; originEpoch++; refreshNeeded = false;
    clearOrigins(originStream);
  }
  function checkedPage(id, reply) {
    if (reply?.threadOriginsDenied || !readerCurrent(reply?.threadOriginNamespace)) {
      loseOrigins();
      return false;
    }
    return reply?.complete === true && reply.stream_id === id && !reply.historyLimited
      && (!reply.sessionGeneration || !originGeneration || reply.sessionGeneration === originGeneration)
      && !reply.threadOriginsIncomplete && !reply.thread_origins_incomplete && Array.isArray(reply.originEvents);
  }
  function acceptOrigins(id, reply, ticket, issued) {
    if (!currentOrigin(id, ticket) || reply.stream_id !== id ||
        (reply.sessionGeneration && originGeneration && reply.sessionGeneration !== originGeneration)) return;
    const page = checkedPage(id, reply) ? reply.originEvents.flatMap(row => {
      const origin = row.raw?.thread_origin;
      if (acceptedAt.get(row.daemon_seq) > issued || deniedAt.get(origin?.thread_id) > issued
        || (Array.isArray(origin?.thread_ids) && origin.thread_ids.some(key => deniedAt.get(key) > issued))) return [];
      // A correction can invalidate the quote without affecting the post.
      // Inherited destinations are withdrawn by their own sequence too.
      if (origin?.parent && acceptedAt.get(origin.parent.daemon_seq) > issued) {
        // A loaded post has already lost its quote under the scoped
        // withdrawal. Do not replay its previous display over that change.
        if (!Array.isArray(reply.events) || retainedEvents(id).some(held => held.daemon_seq === row.daemon_seq)) return [];
        const { parent, ...label } = origin;
        return [{ ...row, raw: { ...row.raw, thread_origin: label } }];
      }
      return [row];
    }) : null;
    if (page && !page.length && reply.originEvents.length && !reply.events) return;
    if (page) for (const row of page) if (Number.isSafeInteger(row.daemon_seq)) {
      acceptedAt.set(row.daemon_seq, issued);
      live.delete(row.daemon_seq);
    }
    const publish = () => onOriginsChanged(id, page, issued);
    if (Array.isArray(reply.events)) {
      // The RPC owns this page. It has not been pushed through the shared frame path.
      const events = reply.events.filter(row => !acceptedAt.has(row.daemon_seq) || acceptedAt.get(row.daemon_seq) === issued
        || !retainedEvents(id).some(held => held.daemon_seq === row.daemon_seq && held.message_id === row.message_id));
      store.applyFrame({ type: 'stream_events', stream_id: id, events }, page ? { page, publish } : undefined);
    } else if (page) {
      // A refresh or an older host has already supplied the ordinary rows.
      replaceOrigins(id, page, undefined, publish);
    }
  }
  function applyLive(frame) {
    const event = frame.event, id = event?.stream_id;
    if (frame.threadOriginsDenied || frame.thread_origins_v1 !== true || event?.kind !== 'ASSIST_TEXT' || !currentOrigin(id, originEpoch)
      || !Number.isSafeInteger(event.daemon_seq) || event.daemon_seq <= 0 || typeof event.message_id !== 'string' || !event.message_id
      || (event.session_generation && event.session_generation !== originGeneration)) return false;
    if (!readerCurrent(frame.threadOriginNamespace)) { loseOrigins(); return false; }
    // A delivered publication repeated after a correction cannot reauthorize the old row.
    if (retainedEvents(id).some(row => row.daemon_seq === event.daemon_seq)) return false;
    const issued = ++order, page = [event];
    store.applyFrame(frame, { page, publish() {
      acceptedAt.set(event.daemon_seq, issued);
      live.set(event.daemon_seq, event.message_id);
      onOriginsChanged(id, page, issued);
    } });
    return true;
  }
  // A paired RPC owns the ordinary rows as well as their proof. If an
  // advisory change supersedes it, repeat the same window once before the
  // paging code consumes the cursor. A second notice can retire the proof
  // but never the successfully read text for this reader.
  const pageStamp = Symbol('paired page');
  const pages = { async requestStreamEvents(args) {
    if (!args.includeThreadOrigins) return cc.requestStreamEvents(args);
    const id = args.streamId, reader = readerEpoch;
    for (let attempt = 0; attempt < 2; attempt++) {
      const ticket = originEpoch, issued = ++order;
      const reply = await cc.requestStreamEvents(args);
      if (!reply?.ok || !Array.isArray(reply.events)) return reply;
      if (reader !== readerEpoch || !currentOrigin(id, originEpoch)) break;
      if (!readerCurrent(reply.threadOriginNamespace)) { loseOrigins(); break; }
      if (ticket === originEpoch || reply.threadOriginsDenied)
        return { ...reply, [pageStamp]: { ticket:originEpoch, issued, reader } };
      if (attempt) {
        const { originEvents, ...ordinary } = reply;
        return { ...ordinary, threadOriginsIncomplete:true, [pageStamp]: { ticket:originEpoch, issued, reader } };
      }
    }
    return { ok: false, error: 'History changed during read' };
  } };
  function originOptions(id) {
    const ticket = originEpoch;
    if (!currentOrigin(id, ticket)) return {};
    const issued = ++order;
    return { includeThreadOrigins: true, onPage(stream, reply) {
      const stamp = reply[pageStamp];
      if (stamp && stamp.reader !== readerEpoch) return;
      // Another notice may arrive between the RPC and its paging callback.
      if (stamp && stamp.ticket !== originEpoch)
        acceptOrigins(stream, { ...reply, threadOriginsIncomplete:true }, originEpoch, stamp.issued);
      else acceptOrigins(stream, reply, stamp?.ticket ?? ticket, stamp?.issued ?? issued);
    } };
  }
  function replaceOrigins(id, page, withdrawal, publish) {
    let projected = false;
    store.replaceThreadOrigins?.(id, page, withdrawal, () => { projected = true; publish(); });
    if (!projected) publish();
  }
  function clearOrigins(id, withdrawal) {
    if (!id) return;
    const issued = ++order;
    if (!withdrawal) {
      live.clear(); acceptedAt.clear(); deniedAt.clear(); refreshBefore = refreshTargets = undefined;
    } else if (withdrawal.threadId) deniedAt.set(withdrawal.threadId, issued);
    else for (const seq of withdrawal.sequences) acceptedAt.set(seq, issued);
    replaceOrigins(id, null, withdrawal, () => onOriginsChanged(id, null, issued, withdrawal));
  }
  function syncPrimary() {
    const session = primaryCurrent(), id = session?.stream_id ?? null, generation = session?.session_generation ?? null;
    if (id === originStream && generation === originGeneration) return;
    const previous = originStream;
    originStream = id; originGeneration = generation; readerEpoch++; originEpoch++; refreshNeeded = false;
    clearOrigins(previous);
    if (id && !gaps.has(id) && (id === previous || retainedEvents(id).length > lazy.HISTORY_PAGE_EVENTS)) { refreshNeeded = true; runOriginRefresh(); }
  }
  const retainedEvents = id => store.getState?.()?.eventBucketsByStream?.[id]?.events || [];
  function runOriginRefresh() {
    if (!state.connected || originJob || originWaiting || !refreshNeeded || !originStream) return;
    const wait = originStartedAt + ORIGIN_REFRESH_MS - Date.now();
    if (wait > 0) {
      originWaiting = true;
      (setTimer || setTimeout)(() => { originWaiting = false; runOriginRefresh(); }, wait);
      return;
    }
    originStartedAt = Date.now();
    const id = originStream, ticket = originEpoch, issued = ++order;
    refreshNeeded = false;
    const sequences = retainedEvents(id).map(event => event.daemon_seq).filter(Number.isSafeInteger);
    const oldest = sequences.length ? Math.min(...sequences) : null;
    const targets = refreshTargets;
    let before = targets ? Math.max(...targets) + 1 : refreshBefore;
    const needRows = oldest == null && state.historyLoads[id]?.status === 'loading';
    refreshBefore = refreshTargets = undefined;
    originJob = (async () => {
      do {
        if (!currentOrigin(id, ticket)) return;
        const reply = await cc.requestStreamEvents({ streamId: id, limit: lazy.HISTORY_PAGE_EVENTS,
          ...(Number.isSafeInteger(before) && { beforeDaemonSeq: before }), includeThreadOrigins: true, ...(!needRows && { originsOnly: true }) });
        if (!currentOrigin(id, ticket)) return;
        if (!reply?.ok || !checkedPage(id, reply)) return;
        // Every complete window can withdraw evidence immediately, even
        // when a later window times out.
        acceptOrigins(id, reply, ticket, issued);
        const next = reply.nextBeforeDaemonSeq;
        if (oldest == null || reply.exhausted || !Number.isSafeInteger(next) || next <= oldest || next >= before) return;
        if (targets) {
          for (const seq of targets) if (seq >= next) targets.delete(seq);
          if (!targets.size) return;
          before = Math.max(...targets) + 1;
        } else {
          before = next;
        }
      } while (currentOrigin(id, ticket));
    })().catch(() => { /* A failed read has no authority to withdraw a name. */ }).finally(() => {
      originJob = null;
      if (refreshNeeded) runOriginRefresh();
    });
  }
  // On reconnect only the retained windows below the walk still need proof.
  function readOrigins(id, before, targets) {
    if (id !== originStream) return;
    if (Number.isSafeInteger(before) && !retainedEvents(id).some(row => row.daemon_seq < before)) return;
    if (!refreshNeeded) { refreshBefore = before; refreshTargets = targets; }
    else if (targets && refreshTargets) for (const seq of targets) refreshTargets.add(seq);
    else refreshBefore = refreshTargets = undefined;
    refreshNeeded = true;
    runOriginRefresh();
  }
  function denyThread(threadId) {
    clearOrigins(originStream, { threadId });
  }
  function invalidateOrigins(id = originStream, refreshOnly = false, notice = {}) {
    if (!id || id !== originStream) return;
    const seq = notice.publication_seq;
    const scoped = Object.hasOwn(notice, 'affected_thread_id') || Object.hasOwn(notice, 'affected_seqs');
    if (refreshOnly && !scoped && Number.isSafeInteger(seq) && seq > 0 && live.has(seq)
      && select(id, 'all')?.transcriptItems?.some(item => item.daemonSeq === seq && item.messageId === live.get(seq)
        && item.threadOrigin?.direction === 'from' && item.threadOrigin.title)) {
      return;
    }
    let targets;
    if (!refreshOnly || scoped) {
      const sequences = notice.affected_seqs, threadId = notice.affected_thread_id;
      let withdrawal;
      const exact = !refreshOnly && !Object.hasOwn(notice, 'publication_seq');
      if (exact && !Object.hasOwn(notice, 'affected_thread_id') && Array.isArray(sequences) && sequences.length
        && sequences.every(value => Number.isSafeInteger(value) && value > 0)) withdrawal = { sequences: new Set(sequences) };
      if (exact && !Object.hasOwn(notice, 'affected_seqs') && typeof threadId === 'string' && /^thr-[0-9a-f]{32}$/.test(threadId))
        withdrawal = { threadId };
      if (!withdrawal) originEpoch++;
      else {
        targets = new Set();
        for (const { daemonSeq, threadOrigin: origin } of select(id, 'all')?.transcriptItems || []) {
          if (!Number.isSafeInteger(daemonSeq)) continue;
          if (withdrawal.sequences?.has(daemonSeq) || withdrawal.sequences?.has(origin?.parent?.daemonSeq)
            || (threadId && (origin?.threadId === threadId || origin?.threadIds?.includes(threadId)))) {
            targets.add(daemonSeq);
            live.delete(daemonSeq);
          }
        }
      }
      clearOrigins(id, withdrawal);
    } else {
      originEpoch++;
      onRefresh();
    }
    if (!targets || targets.size) readOrigins(id, undefined, targets);
  }
  const select = (id, visibleCount) => store.selectSessionDetail(id, { visibleCount, includeDraft: false });
  const held = id => hasRows(select(id, FIRST_ROWS), () => select(id, 'all'));
  const later = (fn, ms) => (setTimer || setTimeout)(fn, ms);
  const readOf = id => reads.get(id) || reads.set(id, { generation: null, fullAt: -Infinity, closedAt: -Infinity,
    failedAt: 0, failures: 0, owed: false, waiting: false, due: false, reread: new Set() }).get(id);
  // Rows whose sender was not proved yet may read differently now. The store takes such a
  // change only together with a new row, so the page that brings the new row must reach them.
  const unproved = id => retainedEvents(id).filter(event => Number.isSafeInteger(event.daemon_seq))
    .sort((a, b) => a.daemon_seq - b.daemon_seq).slice(-lazy.HISTORY_PAGE_EVENTS)
    .filter(event => event.raw?.input_provenance?.kind === 'unknown').map(event => event.daemon_seq);
  const fullPageRead = (id, reply) => Object.assign(readOf(id), {
    generation: reply.sessionGeneration ?? null, fullAt: Date.now(), owed: false, due: false, failures: 0 });
  const fullPageAt = read => Math.max(read.closedAt + FULL_PAGE_QUIET_MS, read.failures
    ? read.failedAt + (lazy.HISTORY_RETRY_DELAYS_MS[read.failures - 1] ?? FULL_PAGE_EVERY_MS) : read.fullAt + FULL_PAGE_EVERY_MS);
  function oweFullPage(id) {
    const read = readOf(id);
    read.owed = true;
    if (read.waiting) return;
    read.waiting = true;
    later(() => {
      read.waiting = false;
      // A chat with a gap, or without a connection, is owed the page again once the gap is closed.
      if (!read.owed || !state.connected || !focused.includes(id) || gaps.has(id)) return;
      if (Date.now() < fullPageAt(read)) { oweFullPage(id); return; }
      read.due = true;
      readNext();
    }, Math.max(0, fullPageAt(read) - Date.now()));
  }

  // How far back a walk goes, or null for a chat that shows no saved row: to the 8th newest row
  // held, but not past the place where the older pages begin, because from there on all was read,
  // also rows the store did not take. An own message carries its sequence as a link.
  function floorOf(id) {
    const seqs = !held(id) ? [] : retainedEvents(id).map(event => event.correlatedDaemonSeq ?? event.daemon_seq)
      .filter(Number.isSafeInteger).sort((a, b) => b - a);
    return seqs.length ? Math.max(seqs[GAP_HELD_ROWS - 1] ?? 0, state.historyPaging[id]?.cursor ?? 0) || seqs.at(-1) : null;
  }
  // The connection dropped: set the floor of each open chat now. Rows that come later, live
  // or by a read that did not finish, must not pass for rows from before the drop.
  function noteDrop() {
    gapRead = null;
    readerEpoch++; originEpoch++; live.clear();
    for (const id of focused) {
      const gap = gaps.get(id);
      if (reads.has(id)) reads.get(id).due = false;
      if (gap) {
        // A second drop: the walk starts over, down to the floor from before the first one.
        Object.assign(gap, { before: null, walked: 0, failures: 0, full: false, waiting: false, stopped: false, lost: gap.lost + 1, provedBefore: undefined, reproved: false, proofFailed: false });
        continue;
      }
      const floor = floorOf(id), read = reads.get(id), session = store.getState?.()?.sessions?.find(item => item.stream_id === id);
      if (!read?.generation) continue; // A Web server that names no generation: the ordinary read, as before.
      if (floor !== null && state.historyLoads[id]?.status === 'loaded' && session?.session_generation === read.generation)
        gaps.set(id, { generation: read.generation, floor, before: null, walked: 0, failures: 0, full: false, waiting: false, stopped: false, lost: 0 });
      // The ordinary newest page comes, and the older pages go on below that.
      else delete state.historyPaging[id];
    }
  }
  function dropGap(id) {
    if (!gaps.delete(id)) return;
    state.eventsLoadedFor.delete(id);
    delete state.historyLoads[id];
  }
  // The ordinary newest page, for a chat whose gap this answer cannot tell.
  function readAfresh(id) {
    dropGap(id);
    delete state.historyPaging[id];
    ensure(id);
  }

  function endGap(id, gap) {
    gaps.delete(id);
    const load = state.historyLoads[id], read = readOf(id);
    if (load) Object.assign(load, { status: 'loaded', settled: true, error: '', exhausted: false });
    read.closedAt = Date.now();
    if (!gap.full) oweFullPage(id);
    if (!gap.reproved) readOrigins(id, gap.provedBefore);
  }
  // One answer below `gap.before`. The gap is closed at its floor or at the start of the history.
  function takeGapPage(id, gap, reply) {
    gap.failures = 0;
    gap.walked += reply.received;
    // A walk this long, or to the start of the history, has read a full newest page.
    if (!gap.full && (gap.walked >= lazy.HISTORY_PAGE_EVENTS || reply.exhausted)) {
      gap.full = true;
      fullPageRead(id, reply);
    }
    const before = reply.nextBeforeDaemonSeq, paging = state.historyPaging[id];
    if (reply.exhausted || before === null || before <= gap.floor) {
      // A chat that was empty when it opened learns here where its older pages begin.
      if (paging?.cursor === null) Object.assign(paging, { cursor: before, exhausted: reply.exhausted });
      endGap(id, gap);
      return;
    }
    gap.before = before;
    // A walk that the store does not end has its own limit, and "Earlier messages" goes further back.
    if (!leaveGap(id, gap) && gap.walked >= PENTACLE_PER_STREAM_MAX_EVENTS) stopGap(id, gap);
  }
  // Whether rows the chat held are gone, for example because a snapshot did not name the chat: the
  // lowest row held is higher than it was since the place of the older pages was set, or there is
  // none. Rows that the store never takes cannot raise it. It needs one look after every change
  // of the store, before the next rows come in: each render names the chats on screen (`ensure`).
  function rowsGone(id) {
    const paging = state.historyPaging[id], low = oldest(id);
    if (!paging) return false;
    if (low !== null && (paging.lowest == null || low < paging.lowest)) paging.lowest = low;
    return paging.lowest != null && low !== paging.lowest;
  }
  // Whether the store has a limit and has reached it. It may then have refused rows as they came
  // in; they were never held, so the lowest row held does not show that.
  function storeFull(id) {
    const current = store.getState?.();
    return retainedEvents(id).length >= PENTACLE_PER_STREAM_MAX_EVENTS - FULL_STORE_SPARE && !current.historyExpandedStreamIds?.includes(id)
      && !current.sessions?.some(item => item.stream_id === id && item.session_kind === 'assistant_composite');
  }
  // Whether the store lacks rows from `place` on that were read. An oldest row above `place`
  // alone can mean rows that the store never takes.
  const pushedOut = (id, place) => (rowsGone(id) || storeFull(id)) && oldest(id) > (place ?? 0);
  // Then what is left has no hole, and older pages go on below its oldest row.
  function olderFromKept(id) {
    const cursor = oldest(id);
    state.historyPaging[id] = { cursor, lowest: cursor, exhausted: false, loading: false, paged: true };
  }
  function leaveGap(id, gap) {
    if (gap.before === null || !pushedOut(id, gap.before)) return false;
    olderFromKept(id);
    endGap(id, gap);
    return true;
  }
  function stopGap(id, gap, error) {
    gap.stopped = true;
    const load = state.historyLoads[id];
    if (load) Object.assign(load, error ? { status: 'error', error, exhausted: true } : { status: 'loaded', settled: true });
    readOrigins(id);
  }
  function gapPageFailed(id, gap, error) {
    const delay = lazy.HISTORY_RETRY_DELAYS_MS[gap.failures++];
    logger.warn?.('[ChatStream] requestStreamEvents failed:', id, error);
    if (delay === undefined) { stopGap(id, gap, error); return; }
    const { lost } = gap;
    gap.waiting = true;
    later(() => { if (gaps.get(id) === gap && gap.lost === lost) { gap.waiting = false; readNext(); } }, delay);
  }

  // One read at a time over all open chats: first the newest page of each, then the rest
  // of the gaps, then the full pages; and in each step the chat in use before the others.
  function readNext() {
    if (gapRead || !state.connected) return;
    const using = inUse(), order = focused.includes(using) ? [using, ...focused.filter(id => id !== using)] : focused;
    const open = order.filter(id => gaps.has(id) && !gaps.get(id).waiting && !gaps.get(id).stopped);
    const id = open.find(item => gaps.get(item).before === null) ?? open[0] ?? order.find(item => reads.get(item)?.due && !gaps.has(item));
    if (!id) return;
    const gap = gaps.get(id) || null, read = readOf(id), waits = !gap || gap.before === null ? unproved(id) : [];
    const limit = gap?.before === null && waits.every(seq => read.reread.has(seq)) ? GAP_FIRST_ROWS : lazy.HISTORY_PAGE_EVENTS;
    const newest = !gap || gap.before === null, job = gapRead = {};
    const { onPage, ...origins } = originOptions(id);
    if (!gap) read.due = false;
    Promise.resolve().then(() => pages.requestStreamEvents({ streamId: id, limit, ...origins, ...(!newest && { beforeDaemonSeq: gap.before }) }))
      .catch(error => ({ ok: false, error: error?.message || error })).then(reply => {
        // A drop has replaced this read; a chat that left the screen no longer needs it.
        if (gapRead !== job) return;
        if (reply?.ok && onPage) {
          onPage(id, reply);
          if (gap && !gap.proofFailed) {
            gap.proofFailed = !Array.isArray(reply.originEvents) || reply.threadOriginsIncomplete || !reply.complete;
            if (!gap.proofFailed) { gap.provedBefore = reply.nextBeforeDaemonSeq; gap.reproved = reply.exhausted; }
          }
        }
        gapRead = null;
        if (gap ? gaps.get(id) !== gap : !focused.includes(id)) { readNext(); return; }
        const failed = !reply?.ok ? String(reply?.error || 'History request failed') : reply.historyLimited ? 'history_limited' : '';
        if (gap && !failed && (reply.complete !== true || reply.sessionGeneration !== gap.generation)) readAfresh(id);
        else if (gap && failed) gapPageFailed(id, gap, failed);
        else if (failed || reply.complete !== true) {
          Object.assign(read, { failures: read.failures + 1, failedAt: Date.now() });
          oweFullPage(id);
        } else {
          for (const seq of waits) read.reread.add(seq);
          if (gap) takeGapPage(id, gap, reply);
          else fullPageRead(id, reply);
        }
        onChange?.(id);
        readNext();
      });
  }

  const forget = id => {
    // Older rows may be gone too, so the way back to them starts from the fresh read.
    delete state.historyPaging[id];
    if (state.historyLoads[id]?.status === 'loading') return;
    state.eventsLoadedFor.delete(id);
    delete state.historyLoads[id];
  };

  const loadOptions = id => {
    const { onPage, ...origins } = originOptions(id);
    return { ...origins, onPage(stream, reply) {
      if (reply.complete === true && !reply.historyLimited) fullPageRead(stream, reply);
      onPage?.(stream, reply);
    } };
  };

  function restart() {
    state.eventsLoadedFor.clear();
    state.historyLoads = {};
    for (const id of focused) ensure(id);
  }

  function ensure(id) {
    if (!id) return;
    // Nothing is left: a gap or a place would speak of rows that are gone. The chat is read as usual.
    if (rowsGone(id) && oldest(id) === null) { dropGap(id); forget(id); }
    if (!state.connected) return;
    if (gaps.has(id)) {
      state.eventsLoadedFor.add(id);
      state.historyLoads[id] ||= { status: 'loading', error: '', attempt: 0 };
      readNext();
      return;
    }
    lazy.ensureChatEventsLoaded(state, id, pages, logger, { onChange, ...loadOptions(id) });
    const load = state.historyLoads[id];
    if (!load || load.status === 'loading' || load.settled) return;
    const rows = held(id);
    if (load.status === 'loaded' && (rows || load.completeEmpty)) { load.settled = true; return; }
    lazy.scheduleHistoryRetry(state, id, pages, logger, {
      hasRows: rows, onChange, setTimer, ...loadOptions(id),
      stillNeeded: stream => focused.includes(stream) && (state.historyLoads[stream]?.status === 'error' || !held(stream)),
    });
  }

  const oldest = id => {
    const events = store.getState?.()?.eventBucketsByStream?.[id]?.events || [];
    return events.reduce((edge, event) => Number.isFinite(event.daemon_seq) && (edge === null || event.daemon_seq < edge)
      ? event.daemon_seq : edge, null);
  };
  // A gap that waits for the reader: its place comes before the older pages below it.
  const stoppedGap = id => { const gap = gaps.get(id); return gap?.stopped ? gap : null; };
  // Before the newest page is read, nobody knows what lies between it and the rows held.
  const olderPushedOut = id => (gaps.has(id) || state.historyLoads[id]?.status === 'loaded') && pushedOut(id, state.historyPaging[id]?.cursor);
  const gapPlace = id => stoppedGap(id)?.before ?? null;
  function olderOptions(id) {
    if (gaps.has(id)) leaveGap(id, gaps.get(id));
    if (olderPushedOut(id)) olderFromKept(id);
    const gap = stoppedGap(id);
    if (!gap || gap.before === null) return originOptions(id);
    let place = gap.before;
    const { onPage, ...origins } = originOptions(id);
    return { ...origins, beforeDaemonSeq: gap.before, gapPlace: () => gapPlace(id), onPage(stream, reply) {
      onPage?.(stream, reply);
      if (gaps.get(stream) !== gap || !gap.stopped || gap.before !== place || reply.historyLimited) { place = undefined; return; }
      if (reply.complete !== true || reply.sessionGeneration !== gap.generation) { readAfresh(stream); return; }
      // A walk that failed goes on by itself again; one at the store's limit stops at once.
      gap.stopped = false;
      Object.assign(state.historyLoads[stream], { status: 'loading', error: '', exhausted: false });
      takeGapPage(stream, gap, reply);
      place = gap.before;
      readNext();
    } };
  }

  return {
    // The chats on screen. A stream that leaves may lose its events to other
    // traffic, so one that comes back is read again.
    focus(ids) {
      const next = [...new Set(ids.filter(Boolean))];
      const changed = next.length !== focused.length || next.some((id, index) => id !== focused[index]);
      if (changed) {
        for (const id of focused) if (!next.includes(id)) { dropGap(id); readOf(id).owed = readOf(id).due = false; }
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
      if (!connected) noteDrop();
      state.connected = !!connected;
      syncPrimary();
      if (state.connected && originStream && !gaps.has(originStream)
        && retainedEvents(originStream).length > lazy.HISTORY_PAGE_EVENTS) refreshNeeded = true;
      restart(); runOriginRefresh();
    },
    // The daemon reconnected without the page ever seeing it go away (its
    // restart grace hides the disconnect), so the open chats are read again.
    reconnected() {
      if (state.connected) {
        noteDrop();
        if (originStream && !gaps.has(originStream) && retainedEvents(originStream).length > lazy.HISTORY_PAGE_EVENTS) refreshNeeded = true;
        restart(); runOriginRefresh();
      }
    },
    invalidateOrigins, applyLive, denyThread, loseOrigins,
    async recoverSend(id) {
      const { onPage, ...origins } = originOptions(id);
      const reply = await pages.requestStreamEvents({ streamId: id, limit: 1, ...origins });
      if (reply?.ok) onPage?.(id, reply);
      return reply;
    },
    retry(id) {
      if (!id || !state.connected) return;
      const gap = stoppedGap(id);
      if (gap && leaveGap(id, gap)) { onChange?.(id); return; }
      if (gap) {
        Object.assign(gap, { stopped: false, failures: 0 });
        Object.assign(state.historyLoads[id], { status: 'loading', error: '', exhausted: false });
        readNext();
        return;
      }
      lazy.ensureChatEventsLoaded(state, id, pages, logger, { retry: true, onChange, ...loadOptions(id) });
    },
    status(id) {
      if (state.connected && (state.historyLoads[id]?.settled || state.historyLoads[id]?.completeEmpty)) return { message: '', retry: false };
      const rows = held(id);
      const status = lazy.chatHistoryStatus({ connected: state.connected, load: state.historyLoads[id], hasRows: rows, hasRendered: true });
      return rows && !status.retry ? { message: '', retry: false } : status;
    },
    hasOlder: id => gapPlace(id) !== null || olderPushedOut(id) || lazy.historyHasOlder(state, id),
    loadingOlder: id => !!state.historyPaging[id]?.loading,
    canFill: id => state.connected && state.historyLoads[id]?.status === 'loaded',
    retained: id => ({ oldest: oldest(id), count: store.getState?.()?.eventBucketsByStream?.[id]?.events?.length || 0 }),
    loadOlder: (id, hasNewRows, stillWanted) => lazy.requestOlderHistory(state, id, pages, logger, {
      onChange, hasNewRows, ...olderOptions(id), expand: stream => store.setHistoryExpanded?.(stream),
      stillWanted: stream => focused.includes(stream) && (!stillWanted || stillWanted(stream)),
    }),
    loadOlderPage(id, stillWanted) {
      const events = store.getState?.()?.eventBucketsByStream?.[id]?.events || [];
      const room = Math.max(0, PENTACLE_PER_STREAM_MAX_EVENTS - events.length);
      if (!room) return Promise.resolve({ ok: false, full: true });
      return lazy.requestOlderHistory(state, id, pages, logger, {
        onChange, ...olderOptions(id), singlePage: true, limit: room,
        stillWanted: stream => focused.includes(stream) && (!stillWanted || stillWanted(stream)),
      });
    },
  };
}

module.exports = { FIRST_ROWS, PAGE_ROWS, PENTACLE_PER_STREAM_MAX_EVENTS, hasRows, newTailRows, rowsFrom, createChatHistory };
