'use strict';
// Injected read-side session: no web bridge, storage, identity, or send path.
// Do not expose to a live viewer without an approved principal-bound bridge.
const { readThreadList, readThreadContext, readTimelinePage } = require('./threads_read_model');
const { rememberBoundary } = require('./history_boundary');
const { createFilingFreshness } = require('./thread_filing');
const fromThread = (row, threadId) => row.subjectStream === `thread:${threadId}` || row.pointer?.thread_id === threadId;
const origin = row => row.subjectStream.startsWith('thread:') ? row.subjectStream.slice(7) : row.pointer.thread_id;
const independent = row => !row.mergedInto && row.id === row.canonicalThreadId;
const homeEntry = (row, stream) => !!stream && row.subjectStream === stream && !stream.startsWith('thread:')
  && (row.subjectKind === 'publication' || row.subjectKind === 'operator_message');
function createThreadReadCache() {
  const listeners = new Set(), pages = new Map(), pendingPages = new Map(), pageFloors = new Map();
  let list = null, listTicket = 0, resetTicket = 0, retired = false;
  function publish(kind, ticket, threadId, rows) {
    for (const listener of listeners) listener({ kind, ticket, threadId, rows });
  }
  function dropPage(threadId, ticket, authorityDrop = false) {
    const savedTicket = pages.get(threadId)?.ticket ?? 0;
    const floor = authorityDrop ? Math.max(ticket, savedTicket) : ticket;
    if (pendingPages.has(threadId)) pageFloors.set(threadId, Math.max(floor, pageFloors.get(threadId) ?? 0));
    if (savedTicket <= floor) pages.delete(threadId);
  }
  function acceptsPage(threadId, ticket) {
    return !retired && ticket > resetTicket && ticket > (pageFloors.get(threadId) ?? 0)
      && ticket >= (pages.get(threadId)?.ticket ?? 0);
  }
  function dropSource(threadId, ticket) {
    for (const [id, saved] of pages) {
      if (id !== threadId && (saved.sources?.has(threadId) || saved.page?.entries.some(row => fromThread(row, threadId))))
        dropPage(id, ticket, true);
    }
  }
  return { get list() { return list; }, get listTicket() { return listTicket; }, get retired() { return retired; }, pages,
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
    acceptList(reply, rows, filings, ticket) {
      if (retired || ticket <= listTicket) return false;
      const redacted = row => !row.stream_id && !row.filing;
      const previous = new Set(list?.reply.threads.filter(redacted).map(row => row.thread_id));
      list = { reply, ticket, filings }; listTicket = ticket;
      const visible = new Set(rows.map(row => row.id));
      const separate = new Set(rows.filter(independent).map(row => row.id));
      for (const [id, saved] of pages) {
        const removed = source => source && source !== id && separate.has(source);
        if (saved.page?.entries.some(row => removed(origin(row))) || [...(saved.sources || [])].some(removed))
          dropPage(id, ticket, true);
      }
      for (const row of rows) {
        if (row.mergedInto || row.canonicalThreadId !== row.id || row.threadState === 'unregistered') dropPage(row.id, ticket, true);
      }
      if (reply.view !== 'open_attention') {
        for (const id of new Set([...pages.keys(), ...pendingPages.keys()])) if (!visible.has(id)) dropPage(id, ticket, true);
      }
      // The private overview keeps the thread identity but omits its stream and filing.
      // A filtered absence alone says nothing about access.
      for (const row of reply.threads) {
        if (!redacted(row) || previous.has(row.thread_id)) continue;
        dropSource(row.thread_id, ticket);
        publish('source', ticket, row.thread_id);
      }
      publish('list', ticket, undefined, rows); return true;
    },
    clear(ticket, kind = 'reset') {
      if (retired || ticket < listTicket) return;
      list = null; listTicket = ticket; resetTicket = ticket; pages.clear(); pageFloors.clear();
      publish(kind, ticket);
    },
    retire() {
      retired = true; list = null; pages.clear(); pageFloors.clear(); pendingPages.clear();
      publish('scope', listTicket);
    },
    deny(threadId, ticket) {
      dropPage(threadId, ticket, true);
      dropSource(threadId, ticket);
      if (list) {
        const readings = new Map(list.filings); readings.delete(threadId);
        list = { ...list, filings: readings, reply: { ...list.reply, threads: list.reply.threads.filter(row => row.thread_id !== threadId) } };
      }
      publish('deny', ticket, threadId);
    },
    beginPage(threadId, ticket) {
      const pending = pendingPages.get(threadId) || new Set(); pending.add(ticket); pendingPages.set(threadId, pending);
      return () => {
        pending.delete(ticket);
        if (!pending.size) { pendingPages.delete(threadId); pageFloors.delete(threadId); }
      };
    },
    dropPage, acceptsPage,
    savePage(threadId, saved) {
      const prior = pages.get(threadId);
      if (!acceptsPage(threadId, saved.ticket)) return;
      pages.delete(threadId); pages.set(threadId, { ...saved, position: prior?.position });
      if (pages.size > 20) {
        const evicted = pages.keys().next().value;
        dropPage(evicted, pages.get(evicted).ticket);
      }
    },
    touchPage(threadId) {
      const saved = pages.get(threadId);
      if (saved) { pages.delete(threadId); pages.set(threadId, saved); }
    },
    rememberPosition(threadId, position) {
      const saved = pages.get(threadId);
      if (saved && !retired) pages.set(threadId, { ...saved, position });
    },
  };
}
function createFixtureReadAdapter({ request, requestList, env = globalThis, onChange = () => {}, getInventory = () => ({}),
  currentQuestions = () => [], onHistoryHidden = () => {},
  factsCurrent = () => true, filings = createFilingFreshness(), cache = createThreadReadCache(), ownsCache = () => true,
  onScopeLost = () => {}, onSelectionLost = () => {}, onSourceDenied = () => {} }) {
  if (typeof request !== 'function') throw new TypeError('fixture request required');
  let listEpoch = 0, selectionEpoch = 0, refreshEpoch = 0;
  // A latest read can retire a confirmed projection only if it was issued
  // after that receipt. Older continuation pages never advance this fence.
  let latestRequested = 0, latestAccepted = 0;
  let list = [], selected = null, context = null, entries = [], boundary = null;
  let historyEpoch = 0, revisionEpoch = 0, recheckThrough = null, recheckTimer = null;
  let historyShowTicket = 0, historyRevision = null;
  let nativeSince = null;
  let sources = new Set(), historyHidden = false, unverifiedChat = null;
  let listSource = null, listTicket = 0, contextSource = null, factsShow = null, factsEpoch = 0;
  let listFilings = new Map(), filingShow = null;
  let initialPage = null, selectionTicket = 0, openingShow = false, cachedPosition = null, revalidation = null;
  let loading = false, error = '', started = false, denied = false;
  filings.observeInventory(getInventory());
  const id = item => JSON.stringify([item.happenedAt, ...item.identity]);
  const compare = (a, b) => {
    if (a.happenedAt !== b.happenedAt) return a.happenedAt > b.happenedAt ? -1 : 1;
    for (const field of ['subjectId', 'subjectKind', 'subjectStream']) {
      if (a[field] !== b[field]) return a[field] < b[field] ? -1 : 1;
    }
    return 0;
  };
  function merge(rows, arrived = false, replace = false) {
    const byId = new Map(entries.map(row => [id(row), row]));
    const result = replace ? new Map() : byId;
    const oldest = entries.at(-1);
    for (const row of rows) {
      const key = id(row), previous = byId.get(key);
      const newArrival = !previous && arrived && (!oldest || compare(row, oldest) < 0);
      result.set(key, previous?.arrived || newArrival ? { ...row, arrived: true } : row);
    }
    entries = [...result.values()].sort(compare);
  }
  // Keep evidence from the previous show until its history has been replaced.
  // A question or a chat stream alone does not identify the source thread.
  function rememberSources() {
    for (const { origin_thread_id: id } of currentQuestions())
      if (id && id !== selected && !list.some(row => row.id === id && independent(row))) sources.add(id);
    for (const row of list) if (row.mergedInto === selected && row.id !== selected) sources.add(row.id);
  }
  const hasOtherThread = () => sources.size > 0 || entries.some(row => origin(row) && origin(row) !== selected);
  const includesSource = id => sources.has(id) || entries.some(row => fromThread(row, id));
  function cancelDeadline() {
    if (recheckTimer !== null) env.clearTimeout(recheckTimer);
    recheckTimer = null;
  }
  function finishRecheck() {
    cancelDeadline();
    recheckThrough = null; historyHidden = false; unverifiedChat = null;
  }
  function hideUnverified() {
    cancelDeadline();
    if (unverifiedChat) {
      if (entries.some(row => unverifiedChat.has(id(row)))) {
        entries = entries.filter(row => !unverifiedChat.has(id(row)));
        onHistoryHidden(); notify();
      }
      return;
    }
    if (historyHidden || !hasOtherThread()) return;
    historyHidden = true;
    onHistoryHidden();
    const own = new Set(currentQuestions().filter(q => q.origin_thread_id === selected).map(q => q.question_id));
    entries = entries.filter(row => fromThread(row, selected) || (row.subjectKind === 'question' && own.has(row.subjectId)));
    boundary = null;
    notify();
  }
  function extendRecheck(oldest) {
    if (oldest && (!recheckThrough || compare(oldest, recheckThrough) > 0)) {
      const { happenedAt, subjectId, subjectKind, subjectStream } = oldest;
      recheckThrough = { happenedAt, subjectId, subjectKind, subjectStream };
    }
  }
  // Keep the mounted range intact for one atomic replacement. Retire the
  // cache immediately so a second reader cannot reopen the old snapshot.
  function recheckHistory(ticket, deniedSource = false, chat = null) {
    historyEpoch++;
    unverifiedChat = chat && new Set(chat.map(id));
    extendRecheck((chat || entries).at(-1));
    retirePage(selected, ticket);
    if (deniedSource) hideUnverified();
    else if (!historyHidden && recheckTimer === null && (unverifiedChat || hasOtherThread()))
      recheckTimer = env.setTimeout(hideUnverified, 5000);
  }
  function beginRevisionCheck(stream) {
    if (hasOtherThread() || (recheckThrough && !unverifiedChat)) recheckHistory();
    else {
      // An assistant reply can post after a merge, above every mark of
      // its source. Verify down to the oldest loaded chat row only.
      const chat = entries.filter(row => homeEntry(row, stream));
      if (!chat.length && !recheckThrough) {
        revisionEpoch++; // An older page may be the first to identify another source.
        // A new filing can precede the oldest loaded row even if the head is unchanged.
        if (boundary?.state === 'finished') {
          boundary = rememberBoundary(boundary);
          notify();
        }
        return false;
      }
      recheckHistory(undefined, false, chat);
    }
    return true;
  }
  function state() {
    const inventory = getInventory();
    filings.observeInventory(inventory);
    const available = !!context && !denied && !openingShow && !recheckThrough && !historyHidden;
    const known = available && !!latestAccepted && !error;
    return { list: list.map(row => ({ ...row, hue: filings.hue(row.id, listFilings.get(row.id), inventory) })), selected,
      context: !denied && context ? { ...context, hue: filings.hue(selected, filingShow, inventory) } : null,
      history: entries.slice().reverse().map(row => ({ ...row, identity: row.identity.slice() })),
      nextKey: boundary?.cursor?.slice() ?? null, latestRequested, latestAccepted, loading, error: denied ? 'Thread unavailable' : error, started, denied,
      hasOlder: known && boundary?.state === 'more', timelineComplete: known && boundary?.state === 'finished',
      retryHistory: available && boundary?.state === 'unknown',
      cachedPosition, historyHidden };
  }
  const notify = (filingOnly = false) => onChange(state(), { filingOnly });
  function allowedList(reply, ticket) {
    if (!Array.isArray(reply?.threads)) return reply;
    const threads = reply.threads.filter(row => filings.allowsBrowse(row?.thread_id, ticket));
    return threads.length === reply.threads.length ? reply : { ...reply, threads };
  }
  function cachedPage(threadId) {
    const saved = cache.pages.get(threadId);
    return saved && filings.allowsBrowse(threadId, saved.ticket) ? saved : null;
  }
  function savePage(page, ticket) {
    // A cached show can restore the thread shell, never a Home exchange.
    if (contextSource?.chat) page = { ...page, entries: page.entries.filter(row => !homeEntry(row, contextSource.stream_id)) };
    if (ownsCache() && contextSource && filings.allowsBrowse(selected, ticket))
      cache.savePage(selected, { page, ticket, contextSource, filingShow, historyRevision, sources });
  }
  function clearExchanges() {
    historyEpoch++;
    const oldest = entries.findLast(row => homeEntry(row, contextSource?.stream_id));
    if (oldest) extendRecheck(oldest);
    entries = entries.filter(row => !homeEntry(row, contextSource?.stream_id));
    latestAccepted = 0;
    notify();
  }
  // Cover every native row in view, including all pages tied at its time.
  // Retain the boundary across refreshes even if a correction empties it.
  function coverNative(since) {
    if (!contextSource?.chat || !Number.isFinite(since)) return;
    nativeSince = Math.min(nativeSince ?? since, since);
    if (latestAccepted && !error && boundary?.state === 'more' && Date.parse(boundary.cursor[0]) >= nativeSince)
      return loadPage(selectionEpoch);
  }
  function retirePage(threadId, ticket = filings.begin()) {
    if (ownsCache()) cache.dropPage(threadId, ticket);
  }
  function adoptList() {
    const previousRow = listSource?.threads.find(row => row.thread_id === selected);
    listTicket = cache.list?.ticket ?? 0;
    listSource = cache.list ? allowedList(cache.list.reply, listTicket) : null;
    listFilings = new Map(cache.list?.filings);
    list = listSource ? readThreadList(listSource, getInventory()) : [];
    const currentRow = listSource?.threads.find(row => row.thread_id === selected);
    if (selected && JSON.stringify(previousRow) !== JSON.stringify(currentRow)) clearFacts();
  }
  adoptList();
  function retireDeniedRows() {
    if (!listSource) return false;
    const remaining = allowedList(listSource, listTicket);
    if (remaining === listSource) return false;
    const ids = new Set(remaining.threads.map(row => row.thread_id));
    for (const id of listFilings.keys()) if (!ids.has(id)) listFilings.delete(id);
    if (selected && !ids.has(selected)) clearFacts();
    listSource = remaining;
    list = readThreadList(listSource, getInventory());
    return true;
  }
  const unsubscribe = filings.subscribe(() => {
    const changed = retireDeniedRows();
    if (selected && !denied && !filings.allowsBrowse(selected, selectionTicket)) {
      invalidateSelection(true, undefined, true); notify(); return;
    }
    notify(!changed);
  });
  const unsubscribeCache = cache.subscribe(({ kind, ticket, threadId }) => {
    adoptList();
    if (kind === 'scope') {
      if (selected) invalidateSelection(false, ticket);
      notify(); onScopeLost(); return;
    }
    if (kind === 'reset' || kind === 'clear') {
      if (selected) invalidateSelection(false, ticket, true);
      error = kind === 'reset' ? 'List unavailable' : '';
      notify(); return;
    }
    // A combined source has already lost its composer, but can still be
    // checking or displaying an authorized link to the surviving thread.
    if (selected && denied && (kind === 'deny' || kind === 'source')) onSourceDenied(threadId);
    if (selected && !denied) {
      const row = list.find(item => item.id === selected);
      if (kind === 'deny' && threadId === selected) invalidateSelection(true, ticket, true);
      else if (kind === 'deny' || (kind === 'source' && threadId !== selected)) {
        // A sibling reader can lose access to a source without a new
        // revision on this thread. Fence even a still-unseen older page.
        onSourceDenied(threadId);
        if (includesSource(threadId)) {
          recheckHistory(ticket, true);
          sources.delete(threadId);
        } else historyEpoch++;
      } else if (kind === 'list') {
        const separate = new Set(list.filter(independent).map(item => item.id));
        const lost = new Set([...sources, ...entries.map(origin)].filter(id => id && id !== selected && separate.has(id)));
        for (const id of lost) onSourceDenied(id, true);
        if (lost.size) recheckHistory(ticket, true);
        for (const id of lost) sources.delete(id);
        rememberSources();
        if ((!row && listSource.view !== 'open_attention') || (row && (row.mergedInto
          || (row.canonicalThreadId && row.canonicalThreadId !== selected) || row.threadState === 'unregistered'))) {
          invalidateSelection(false, ticket, true);
        } else if (!row && !openingShow) revalidateFiltered(ticket);
        else error = '';
      }
    } else if (kind === 'list') error = '';
    notify();
  });
  function clearFacts() {
    factsShow = null;
    if (context) context = { ...context, detailFacts: null };
    return ++factsEpoch;
  }
  function refreshFacts() {
    if (!context) return;
    const currentListRow = listSource?.threads.find(row => row.thread_id === selected);
    const detailFacts = factsShow && readThreadContext(factsShow, selected, {
      factsFresh: true, currentListRow,
    }).detailFacts;
    context = { ...context, detailFacts: detailFacts || null };
  }
  function acceptFacts(reply, ticket) {
    if (ticket === factsEpoch && factsCurrent(reply, selected)) factsShow = reply;
    refreshFacts();
  }
  function invalidateDetailFacts() {
    const hadFacts = !!context?.detailFacts;
    clearFacts();
    if (hadFacts) notify();
  }
  function refreshInventory({ invalidateFacts = false } = {}) {
    if (invalidateFacts) clearFacts();
    if (listSource) list = readThreadList(listSource, getInventory());
    if (context && contextSource) {
      const { lane, laneState, homeLaneId, hue } = readThreadContext(contextSource, selected, getInventory());
      context = { ...context, lane, laneState, homeLaneId, hue };
    }
    if (listSource || context) notify(!!context && !invalidateFacts);
  }
  function clear() {
    finishRecheck();
    if (ownsCache()) cache.clear(filings.begin(), 'clear');
    clearFacts(); listSource = null; listTicket = 0; contextSource = null;
    listFilings.clear(); filingShow = null;
    listEpoch++; selectionEpoch++; list = []; selected = null; context = null;
    entries = []; boundary = null; initialPage = null; latestAccepted = 0; loading = false; error = ''; started = false; denied = false; openingShow = false; cachedPosition = null;
    if (ownsCache()) { filings.invalidateAll(); filings.publish(); }
    notify();
  }
  function deselect() {
    finishRecheck();
    clearFacts(); contextSource = null;
    filingShow = null;
    selectionEpoch++; selected = null; context = null; entries = []; boundary = null;
    initialPage = null; latestAccepted = 0; loading = false; error = ''; started = false; denied = false; openingShow = false; cachedPosition = null; notify();
  }
  function invalidateSelection(retainSelection = false, ticket, notifyOwner = false) {
    finishRecheck();
    // Invalidate in-flight show and timeline requests without choosing a
    // replacement. A later selection must start with a fresh show.
    const previous = selected;
    if (previous) { retirePage(previous, ticket); filings.invalidate(previous); }
    filingShow = null;
    selectionEpoch++; clearFacts(); contextSource = null;
    if (!retainSelection) selected = null;
    context = null; entries = []; initialPage = null; boundary = null; latestAccepted = 0;
    loading = false; started = false; denied = retainSelection; openingShow = false; cachedPosition = null; error = 'Thread unavailable';
    if (notifyOwner && previous) onSelectionLost(previous);
    filings.publish();
  }
  function revalidateFiltered(ticket) {
    // An attention-filtered absence is not an access decision. The selected
    // reader, not another list consumer, verifies its exact thread again.
    const current = selectionEpoch, threadId = selected, factsTicket = clearFacts();
    filingShow = null;
    const pending = (async () => {
      let shown;
      try { shown = await show(threadId); } catch (_) {}
      if (current !== selectionEpoch || ticket !== cache.listTicket || denied) return;
      if (!shown || shown.detail.mergedInto || (shown.detail.canonicalThreadId && shown.detail.canonicalThreadId !== threadId)
        || shown.detail.state === 'unregistered') invalidateSelection(false, ticket, true);
      else {
        // A newer reading that came first keeps the name it brought.
        contextSource = shown.reply; context = shown.late && context ? { ...shown.detail, title: context.title } : shown.detail;
        acceptFacts(shown.reply, factsTicket); error = '';
      }
      notify();
    })();
    revalidation = { ticket, pending };
  }
  async function show(threadId, filingOnly = false, readingHistory = false) {
    const ticket = filings.begin(), epoch = selectionEpoch;
    const current = () => epoch === selectionEpoch && selected === threadId && !denied;
    let late = false;
    try {
      const reply = await request({ type: 'thread_ledger.thread.show', thread_id: threadId, include_context: true }, false, filingOnly);
      const detail = { ...readThreadContext(reply, threadId, getInventory()), state: reply.state ?? null,
        canonicalThreadId: reply.canonical_thread_id ?? null, mergedInto: reply.merged_into ?? null };
      if (current()) {
        const reading = filings.observe(threadId, detail.filing, ticket, filingShow);
        late = reading === filingShow;
        if (!late) {
          filingShow = reading;
          contextSource = reply;
          if (context) {
            const { title, lane, laneState, homeLaneId, filing } = detail;
            context = { ...context, title, lane, laneState, homeLaneId, filing };
          }
        }
        // A new lead invalidates filing during this very show. Its revision
        // still governs history unless a newer show has already arrived.
        if (ticket > historyShowTicket) {
          const changed = historyRevision && historyRevision !== reply.revision;
          historyShowTicket = ticket; historyRevision = reply.revision;
          if (changed && beginRevisionCheck(reply.stream_id) && !readingHistory && !openingShow) void refreshLatest();
        }
        filings.publish();
      }
      return { reply, detail, late };
    } catch (error) {
      if (current()) {
        filingShow = filings.observe(threadId, null, ticket, filingShow);
        filings.publish();
      }
      throw error;
    }
  }
  async function loadList({ isCurrent, onAccepted, passive = false } = {}) {
    const epoch = ++listEpoch;
    let ticket = filings.begin();
    const current = () => epoch === listEpoch && ownsCache() && !cache.retired && (!isCurrent || isCurrent());
    try {
      let response;
      if (requestList) {
        const result = await requestList(ticket, passive);
        ticket = result.ticket;
        if (result.error) throw result.error;
        response = result.response;
      } else response = await request({ type: 'thread_ledger.thread.list', overview: true, view: 'open_attention' }, passive);
      if (!current() || ticket < cache.listTicket) return;
      if (ticket === cache.listTicket) {
        if (cache.list) onAccepted?.(cache.list.reply);
        return;
      }
      const reply = allowedList(response, ticket);
      const rows = readThreadList(reply, getInventory());
      const prior = cache.list?.filings || new Map();
      const readings = new Map();
      for (const row of rows) readings.set(row.id, filings.observe(row.id, row.filing, ticket, prior.get(row.id)));
      for (const id of prior.keys()) if (!readings.has(id)) filings.observe(id, null, ticket);
      if (cache.acceptList(reply, rows, readings, ticket)) {
        filings.publish(); onAccepted?.(reply);
        if (revalidation?.ticket === ticket) await revalidation.pending;
      }
    } catch (_) {
      if (current() && ticket >= cache.listTicket) {
        for (const id of cache.list?.filings.keys() || []) filings.observe(id, null, ticket);
        cache.clear(ticket); filings.publish();
      }
    }
  }
  async function loadPage(epoch, replaceCached = false, mayRetry = true) {
    if (!selected || !context || denied || openingShow || loading) return;
    if (!replaceCached && (recheckThrough || boundary?.state === 'finished')) return;
    // A cached page without an accepted live head must first revalidate that head.
    if (started && (!latestAccepted || !boundary?.cursor)) replaceCached = true;
    const previous = boundary;
    const threadId = selected, factsTicket = factsEpoch;
    const cursor = replaceCached ? null : previous?.cursor?.slice() ?? null;
    const pageTicket = filings.begin(), history = historyEpoch, revision = revisionEpoch;
    const finishPage = cache.beginPage(threadId, pageTicket);
    let retry = false;
    loading = true; error = ''; notify();
    try {
      const payload = { type: 'thread_ledger.timeline', thread: threadId, full: true,
        ...(cursor ? { after_key: cursor } : {}) };
      const latest = cursor ? null : ++latestRequested;
      const reply = await request(payload);
      if (epoch !== selectionEpoch || selected !== threadId || history !== historyEpoch || (cursor && previous !== boundary)) return;
      if (revision !== revisionEpoch) {
        retry = mayRetry && !recheckThrough;
        return;
      }
      let page = readTimelinePage(reply, cursor);
      // A continuation may be the first page to identify a second thread.
      // Keep the cursor for a fresh read if undo raced that request.
      if (cursor && page.entries.some(row => {
        const source = origin(row);
        return source && source !== threadId && listTicket > pageTicket
          && list.some(item => item.id === source && independent(item));
      })) return;
      if (latest !== null && !cache.acceptsPage(threadId, pageTicket)) {
        const newer = cachedPage(threadId);
        if (!newer || newer.ticket <= pageTicket) return;
        page = newer.page;
      }
      if (!page.nextKey && !page.exhausted) throw new Error('Incomplete timeline');
      if (replaceCached) { entries = []; cachedPosition = null; finishRecheck(); }
      merge(page.entries);
      // The decoder verifies next_key against the final source row before
      // the view reverses ledger order. Never derive it from displayed rows.
      boundary = rememberBoundary(cursor ? previous : null, page); started = true;
      if (latest !== null) { latestAccepted = latest; savePage(page, pageTicket); }
    } catch (_) { if (epoch === selectionEpoch && history === historyEpoch && revision === revisionEpoch && previous === boundary) {
      boundary = rememberBoundary(boundary);
      if (contextSource?.chat) clearExchanges();
      if (replaceCached && (recheckThrough || recheckTimer !== null)) hideUnverified();
      if (factsTicket === factsEpoch) clearFacts();
      if (!replaceCached) error = 'History unavailable';
    } }
    finally {
      finishPage();
      if (epoch === selectionEpoch) {
        loading = false;
        if (retry) await loadPage(epoch, replaceCached, false);
        else notify();
      }
    }
  }
  async function select(threadId, onShowReady = () => {}) {
    if (typeof threadId !== 'string' || !threadId) throw new TypeError('threadId required');
    const epoch = ++selectionEpoch;
    nativeSince = null;
    finishRecheck();
    const factsTicket = clearFacts(); contextSource = null; filingShow = null;
    selectionTicket = filings.begin();
    selected = threadId; context = null; entries = []; initialPage = null; boundary = null; latestAccepted = 0;
    started = false; loading = false; denied = false; error = ''; openingShow = true; cachedPosition = null;
    const saved = cachedPage(threadId);
    historyRevision = saved?.historyRevision ?? null;
    sources = new Set(saved?.sources);
    rememberSources();
    if (saved) {
      cache.touchPage(threadId); cachedPosition = saved.position ?? null;
      contextSource = saved.contextSource; filingShow = saved.filingShow;
      context = readThreadContext(contextSource, threadId, getInventory());
      entries = saved.page.entries.slice(); boundary = rememberBoundary(null, saved.page); started = true;
    }
    notify();
    try {
      const shown = await show(threadId);
      if (epoch !== selectionEpoch || selected !== threadId) return;
      openingShow = false;
      context = shown.detail; contextSource = shown.reply;
      // Preserve the selected identity. No silent switch to a merge survivor.
      if (context.mergedInto || (context.canonicalThreadId && context.canonicalThreadId !== threadId)
        || context.state === 'unregistered') {
        retirePage(threadId);
        clearFacts(); contextSource = null; context = null; entries = []; boundary = null; started = false; loading = false;
        error = 'Thread unavailable'; notify(); return;
      }
      acceptFacts(shown.reply, factsTicket);
      onShowReady();
      notify();
      const pending = loadPage(epoch, !!saved); initialPage = pending;
      try { await pending; } finally { if (initialPage === pending) initialPage = null; }
    } catch (_) { if (epoch === selectionEpoch && selected === threadId) {
      openingShow = false;
      retirePage(threadId);
      clearFacts(); contextSource = null; context = null; entries = []; boundary = null; started = false; loading = false; cachedPosition = null;
      error = 'Thread unavailable'; notify();
    } }
  }
  async function refreshLatest({ refreshShow = false, refreshFiling = false } = {}) {
    if (!selected || !context || denied || openingShow) return;
    const threadId = selected, epoch = selectionEpoch, ticket = ++refreshEpoch;
    const current = () => epoch === selectionEpoch && selected === threadId && ticket === refreshEpoch;
    let atRequest = boundary;
    const hadFacts = context.detailFacts !== null;
    const factsTicket = clearFacts();
    // A continuation already in flight may be the first page with a link.
    // A newer read takes precedence even if the registry revision is unchanged.
    if (contextSource?.chat) historyEpoch++;
    let finishPage = () => {};
    if (hadFacts) notify();
    try {
      // An initial read and a refresh must establish one continuous window.
      if (initialPage && !contextSource?.chat) await initialPage;
      if (!current()) return;
      let shown = null;
      if (refreshShow || refreshFiling) {
        try { shown = await show(threadId, !refreshShow, true); } catch (_) {
          if (current() && contextSource?.chat) clearExchanges();
          if (refreshShow) return false;
        }
        if (!current()) return false;
      }
      // Capture after show has applied any revision, before the timeline read.
      atRequest = boundary;
      // Corrections to Home links need not change the thread revision.
      // Reuse the same replacement range and omission checks as a revision.
      if (contextSource?.chat && !recheckThrough) {
        const chat = entries.filter(row => homeEntry(row, contextSource.stream_id));
        if (chat.length) recheckHistory(undefined, false, chat);
      }
      // Publish only a complete bridge between the latest and loaded windows.
      const unseen = new Set(entries.map(id)), fresh = [], cursors = new Set();
      let cursor = null, firstPage = null, page, history = historyEpoch;
      const latest = ++latestRequested, pageTicket = filings.begin(), revision = revisionEpoch;
      finishPage = cache.beginPage(threadId, pageTicket);
      do {
        const reply = await request({ type: 'thread_ledger.timeline', thread: threadId, full: true,
          ...(cursor ? { after_key: cursor } : {}) });
        if (!current() || history !== historyEpoch || revision !== revisionEpoch || !cache.acceptsPage(threadId, pageTicket)) return;
        if (!cursor && boundary !== atRequest) return;
        page = readTimelinePage(reply, cursor);
        if (!firstPage) firstPage = page;
        fresh.push(...page.entries);
        if (page.exhausted) break;
        if (!page.nextKey) throw new Error('Incomplete timeline');
        const oldest = page.entries.at(-1);
        const needEarlier = contextSource?.chat && nativeSince !== null && Date.parse(oldest.happenedAt) >= nativeSince;
        const before = unseen.size;
        for (const row of page.entries) {
          unseen.delete(id(row));
          unverifiedChat?.delete(id(row));
        }
        // An omission in the covered interval is authoritative now, even
        // when we still need another page to finish the replacement.
        const missing = row => compare(row, oldest) <= 0 && unseen.has(id(row));
        // A gap outside the chat still calls for the whole range. The
        // completing response withdraws omissions in the swap below.
        if (unverifiedChat && entries.some(row => missing(row) && !unverifiedChat.has(id(row))))
          extendRecheck(entries.at(-1));
        if (!needEarlier && unverifiedChat && compare(oldest, recheckThrough) >= 0) break;
        if (entries.some(missing)) {
          if (!recheckThrough) recheckHistory(pageTicket - 1);
          history = historyEpoch;
          if (unverifiedChat) onHistoryHidden();
          else hideUnverified();
          if (entries.some(missing)) {
            entries = entries.filter(row => !missing(row));
            notify();
          }
        } else if (!needEarlier && !recheckThrough && (!before || unseen.size < before)) break;
        if (!needEarlier && recheckThrough && compare(oldest, recheckThrough) >= 0) break;
        const token = JSON.stringify(page.nextKey);
        if (cursors.has(token)) throw new Error('Timeline cursor did not advance');
        cursors.add(token); cursor = page.nextKey;
      } while (true);
      // A confirmed end also withdraws rows beyond a changed last key.
      // Otherwise an overlapping latest page can leave a deeper tail intact.
      const replace = page.exhausted || !!recheckThrough || !entries.length;
      const tail = !page.exhausted && unverifiedChat && page.nextKey ? entries.filter(row => compare(row, page.entries.at(-1)) > 0) : [];
      if (unverifiedChat?.size) onHistoryHidden();
      merge(tail.length ? fresh.concat(tail) : fresh, started, replace);
      boundary = rememberBoundary(replace && !tail.length ? null : boundary, page);
      if (recheckThrough || historyHidden) { sources = new Set(); rememberSources(); }
      finishRecheck(); started = true;
      latestAccepted = latest;
      savePage(firstPage, pageTicket);
      if (shown && refreshShow) acceptFacts(shown.reply, factsTicket);
      error = ''; notify();
    } catch (failure) {
      // Retry a pending range on the next refresh. A timeout cannot
      // restore unverified rows or their cursor.
      if (current() && boundary === atRequest) {
        // A passive timeout alone supplies no reason to reopen a confirmed end.
        if (failure?.code !== 'thread_read_timeout' || boundary?.state !== 'finished')
          boundary = rememberBoundary(boundary);
        if (contextSource?.chat) clearExchanges();
        if (recheckThrough || recheckTimer !== null) hideUnverified();
        if (!started) error = 'History unavailable';
        notify();
      }
    } finally { finishPage(); }
  }
  function denySelection(threadId) {
    if (selected !== threadId || denied) return;
    filings.denyBrowse(threadId);
    const ticket = filings.begin();
    if (ownsCache()) cache.deny(threadId, ticket);
    if (!denied) invalidateSelection(true, ticket);
    notify();
  }
  function invalidateFiling(threadId) {
    filings.invalidate(threadId);
    if (selected === threadId) filingShow = null;
    filings.publish();
  }
  return { loadList, select, deselect, denySelection, rememberSources, loadOlder: () => loadPage(selectionEpoch), refreshLatest,
    readShow: async (threadId, filingOnly = false) => (await show(threadId, filingOnly)).reply,
    refreshFiling: () => selected && context && !denied && !openingShow ? show(selected, true) : Promise.resolve(),
    refreshInventory, invalidateDetailFacts, invalidateFiling, clear, clearExchanges, coverNative, snapshot: state,
    hasCachedList: () => !!listSource, hasCachedPage: id => !!cachedPage(id),
    rememberPosition: (id, position) => { if (ownsCache()) cache.rememberPosition(id, position); },
    destroy() { finishRecheck(); unsubscribe(); unsubscribeCache(); listEpoch++; selectionEpoch++; } };
}
module.exports = { createFixtureReadAdapter, createThreadReadCache, homeEntry };
