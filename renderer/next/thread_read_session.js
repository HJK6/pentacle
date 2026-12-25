'use strict';
// Injected read-side session: no web bridge, storage, identity, or send path.
// Do not expose to a live viewer without an approved principal-bound bridge.
const { readThreadList, readThreadContext, readTimelinePage } = require('./threads_read_model');
const { createFilingFreshness } = require('./thread_filing');
function createThreadReadCache() {
  const listeners = new Set(), pages = new Map(), pendingPages = new Map(), pageFloors = new Map();
  let list = null, listTicket = 0, resetTicket = 0, retired = false;
  function publish(kind, ticket, threadId) {
    for (const listener of listeners) listener({ kind, ticket, threadId });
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
  return { get list() { return list; }, get listTicket() { return listTicket; }, get retired() { return retired; }, pages,
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); },
    acceptList(reply, rows, filings, ticket) {
      if (retired || ticket <= listTicket) return false;
      list = { reply, ticket, filings }; listTicket = ticket;
      const visible = new Set(rows.map(row => row.id));
      for (const row of rows) {
        if (row.mergedInto || row.canonicalThreadId !== row.id || row.threadState === 'unregistered') dropPage(row.id, ticket, true);
      }
      if (reply.view !== 'open_attention') {
        for (const id of new Set([...pages.keys(), ...pendingPages.keys()])) if (!visible.has(id)) dropPage(id, ticket, true);
      }
      publish('list', ticket); return true;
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
function createFixtureReadAdapter({ request, requestList, onChange = () => {}, getInventory = () => ({}),
  factsCurrent = () => true, filings = createFilingFreshness(), cache = createThreadReadCache(), ownsCache = () => true,
  onScopeLost = () => {}, onSelectionLost = () => {} }) {
  if (typeof request !== 'function') throw new TypeError('fixture request required');
  let listEpoch = 0, selectionEpoch = 0, refreshEpoch = 0;
  // A latest read can retire a confirmed projection only if it was issued
  // after that receipt. Older continuation pages never advance this fence.
  let latestRequested = 0, latestAccepted = 0;
  let list = [], selected = null, context = null, entries = [], nextKey = null;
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
  function merge(rows, arrived = false) {
    const byId = new Map(entries.map(row => [id(row), row]));
    const oldest = entries.at(-1);
    for (const row of rows) {
      const key = id(row), previous = byId.get(key);
      const newArrival = !previous && arrived && (!oldest || compare(row, oldest) < 0);
      byId.set(key, previous?.arrived || newArrival ? { ...row, arrived: true } : row);
    }
    entries = [...byId.values()].sort(compare);
  }
  function state() {
    const inventory = getInventory();
    filings.observeInventory(inventory);
    return { list: list.map(row => ({ ...row, hue: filings.hue(row.id, listFilings.get(row.id), inventory) })), selected,
      context: !denied && context ? { ...context, hue: filings.hue(selected, filingShow, inventory) } : null,
      history: entries.slice().reverse().map(row => ({ ...row, identity: row.identity.slice() })),
      nextKey: nextKey && nextKey.slice(), latestRequested, latestAccepted, loading, error: denied ? 'Thread unavailable' : error, started, denied,
      cachedPosition };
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
    if (ownsCache() && contextSource && filings.allowsBrowse(selected, ticket))
      cache.savePage(selected, { page, ticket, contextSource, filingShow });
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
    if (selected && !denied) {
      const row = list.find(item => item.id === selected);
      if (kind === 'deny' && threadId === selected) invalidateSelection(true, ticket, true);
      else if (kind === 'list') {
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
    if (ownsCache()) cache.clear(filings.begin(), 'clear');
    clearFacts(); listSource = null; listTicket = 0; contextSource = null;
    listFilings.clear(); filingShow = null;
    listEpoch++; selectionEpoch++; list = []; selected = null; context = null;
    entries = []; nextKey = null; initialPage = null; latestAccepted = 0; loading = false; error = ''; started = false; denied = false; openingShow = false; cachedPosition = null;
    if (ownsCache()) { filings.invalidateAll(); filings.publish(); }
    notify();
  }
  function deselect() {
    clearFacts(); contextSource = null;
    filingShow = null;
    selectionEpoch++; selected = null; context = null; entries = []; nextKey = null;
    initialPage = null; latestAccepted = 0; loading = false; error = ''; started = false; denied = false; openingShow = false; cachedPosition = null; notify();
  }
  function invalidateSelection(retainSelection = false, ticket, notifyOwner = false) {
    // Invalidate in-flight show and timeline requests without choosing a
    // replacement. A later selection must start with a fresh show.
    const previous = selected;
    if (previous) { retirePage(previous, ticket); filings.invalidate(previous); }
    filingShow = null;
    selectionEpoch++; clearFacts(); contextSource = null;
    if (!retainSelection) selected = null;
    context = null; entries = []; initialPage = null; nextKey = null; latestAccepted = 0;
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
  async function show(threadId, filingOnly = false) {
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
  async function loadPage(epoch, replaceCached = false) {
    if (!selected || !context || denied || openingShow || loading || (!replaceCached && started && nextKey === null)) return;
    const threadId = selected, cursor = !replaceCached && started ? nextKey.slice() : null, factsTicket = factsEpoch;
    const pageTicket = filings.begin();
    const finishPage = cache.beginPage(threadId, pageTicket);
    loading = true; error = ''; notify();
    try {
      const payload = { type: 'thread_ledger.timeline', thread: threadId, full: true,
        ...(cursor ? { after_key: cursor } : {}) };
      const latest = cursor ? null : ++latestRequested;
      const reply = await request(payload);
      if (epoch !== selectionEpoch || selected !== threadId) return;
      let page = readTimelinePage(reply);
      if (latest !== null && !cache.acceptsPage(threadId, pageTicket)) {
        const newer = cachedPage(threadId);
        if (!newer || newer.ticket <= pageTicket) return;
        page = newer.page;
      }
      if (replaceCached) { entries = []; cachedPosition = null; }
      merge(page.entries);
      // The decoder verifies next_key against the final source row before
      // the view reverses ledger order. Never derive it from displayed rows.
      nextKey = page.nextKey; started = true;
      if (latest !== null) { latestAccepted = latest; savePage(page, pageTicket); }
    } catch (_) { if (epoch === selectionEpoch) {
      if (factsTicket === factsEpoch) clearFacts();
      if (!replaceCached) error = 'History unavailable';
    } }
    finally { finishPage(); if (epoch === selectionEpoch) { loading = false; notify(); } }
  }
  async function select(threadId, onShowReady = () => {}) {
    if (typeof threadId !== 'string' || !threadId) throw new TypeError('threadId required');
    const epoch = ++selectionEpoch;
    const factsTicket = clearFacts(); contextSource = null; filingShow = null;
    selectionTicket = filings.begin();
    selected = threadId; context = null; entries = []; initialPage = null; nextKey = null; latestAccepted = 0;
    started = false; loading = false; denied = false; error = ''; openingShow = true; cachedPosition = null;
    const saved = cachedPage(threadId);
    if (saved) {
      cache.touchPage(threadId); cachedPosition = saved.position ?? null;
      contextSource = saved.contextSource; filingShow = saved.filingShow;
      context = readThreadContext(contextSource, threadId, getInventory());
      entries = saved.page.entries.slice(); nextKey = saved.page.nextKey; started = true;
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
        clearFacts(); contextSource = null; context = null; entries = []; nextKey = null; started = false; loading = false;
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
      clearFacts(); contextSource = null; context = null; entries = []; nextKey = null; started = false; loading = false; cachedPosition = null;
      error = 'Thread unavailable'; notify();
    } }
  }
  async function refreshLatest({ refreshShow = false, refreshFiling = false } = {}) {
    if (!selected || !context || denied || openingShow) return;
    const threadId = selected, epoch = selectionEpoch, ticket = ++refreshEpoch;
    const current = () => epoch === selectionEpoch && selected === threadId && ticket === refreshEpoch;
    const hadFacts = context.detailFacts !== null;
    const factsTicket = clearFacts();
    let finishPage = () => {};
    if (hadFacts) notify();
    try {
      // An initial read and a refresh must establish one continuous window.
      if (initialPage) await initialPage;
      if (!current()) return;
      let shown = null;
      if (refreshShow || refreshFiling) {
        try { shown = await show(threadId, !refreshShow); } catch (_) { if (refreshShow) return false; }
        if (!current()) return false;
      }
      // Publish only a complete bridge between the latest and loaded windows.
      const known = new Set(entries.map(id)), fresh = [], cursors = new Set();
      let cursor = null, firstPage = null;
      const latest = ++latestRequested, pageTicket = filings.begin();
      finishPage = cache.beginPage(threadId, pageTicket);
      do {
        const reply = await request({ type: 'thread_ledger.timeline', thread: threadId, full: true,
          ...(cursor ? { after_key: cursor } : {}) });
        if (!current()) return;
        const page = readTimelinePage(reply);
        if (!firstPage) firstPage = page;
        fresh.push(...page.entries);
        if (!known.size || page.entries.some(row => known.has(id(row))) || !page.nextKey) break;
        const token = JSON.stringify(page.nextKey);
        if (cursors.has(token)) throw new Error('Timeline cursor did not advance');
        cursors.add(token); cursor = page.nextKey;
      } while (true);
      if (!cache.acceptsPage(threadId, pageTicket)) return;
      merge(fresh, started);
      latestAccepted = latest;
      savePage(firstPage, pageTicket);
      // A successful empty initial load has no older cursor to preserve.
      if (!started || !known.size) { nextKey = firstPage.nextKey; started = true; }
      if (shown && refreshShow) acceptFacts(shown.reply, factsTicket);
      error = ''; notify();
    } catch (_) {
      // Once a scoped page has been shown, a background failure leaves that
      // window and its cursor alone. Explicit refusal invalidates the selection.
      if (current() && !started) { error = 'History unavailable'; notify(); }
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
  return { loadList, select, deselect, denySelection, loadOlder: () => loadPage(selectionEpoch), refreshLatest,
    readShow: async (threadId, filingOnly = false) => (await show(threadId, filingOnly)).reply,
    refreshFiling: () => selected && context && !denied && !openingShow ? show(selected, true) : Promise.resolve(),
    refreshInventory, invalidateDetailFacts, invalidateFiling, clear, snapshot: state,
    hasCachedList: () => !!listSource, hasCachedPage: id => !!cachedPage(id),
    rememberPosition: (id, position) => { if (ownsCache()) cache.rememberPosition(id, position); },
    destroy() { unsubscribe(); unsubscribeCache(); listEpoch++; selectionEpoch++; } };
}
module.exports = { createFixtureReadAdapter, createThreadReadCache };
