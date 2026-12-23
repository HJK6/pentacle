'use strict';
// Injected read-side session: no web bridge, storage, identity, or send path.
// Do not expose to a live viewer without an approved principal-bound bridge.
const { readThreadList, readThreadContext, readTimelinePage } = require('./threads_read_model');
const { createFilingFreshness } = require('./thread_filing');
function createThreadReadCache() {
  const listeners = new Set();
  return { list: null, listTicket: 0, resetTicket: 0, pages: new Map(), pageFloors: new Map(),
    publish() { for (const listener of listeners) listener(); },
    subscribe(listener) { listeners.add(listener); return () => listeners.delete(listener); } };
}
function createFixtureReadAdapter({ request, requestList, onChange = () => {}, getInventory = () => ({}),
  factsCurrent = () => true, filings = createFilingFreshness(), cache = createThreadReadCache(), ownsCache = () => true }) {
  if (typeof request !== 'function') throw new TypeError('fixture request required');
  let listEpoch = 0, selectionEpoch = 0, refreshEpoch = 0;
  // A latest read can retire a confirmed projection only if it was issued
  // after that receipt. Older continuation pages never advance this fence.
  let latestRequested = 0, latestAccepted = 0;
  let list = [], selected = null, context = null, entries = [], nextKey = null;
  let listSource = null, listTicket = 0, contextSource = null, factsShow = null, factsEpoch = 0;
  let listFilings = new Map(), filingShow = null;
  let initialPage = null, selectionTicket = 0, openingShow = false;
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
      nextKey: nextKey && nextKey.slice(), latestRequested, latestAccepted, loading, error: denied ? 'Thread unavailable' : error, started, denied };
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
    if (!ownsCache() || !contextSource || ticket <= cache.resetTicket || ticket <= (cache.pageFloors.get(selected) ?? 0)
      || !filings.allowsBrowse(selected, ticket)
      || ticket < (cache.pages.get(selected)?.ticket ?? 0)) return;
    cache.pages.set(selected, { page, ticket, contextSource, filingShow });
  }
  function retirePage(threadId, ticket = filings.begin()) {
    if (!ownsCache()) return;
    cache.pageFloors.set(threadId, Math.max(ticket, cache.pageFloors.get(threadId) ?? 0));
    if ((cache.pages.get(threadId)?.ticket ?? 0) <= ticket) cache.pages.delete(threadId);
  }
  function clearCache(ticket = filings.begin()) {
    if (ownsCache() && ticket >= cache.listTicket) {
      cache.list = null; cache.listTicket = ticket; cache.resetTicket = ticket;
      cache.pages.clear(); cache.pageFloors.clear(); cache.publish();
    }
  }
  if (cache.list) {
    listTicket = cache.list.ticket;
    listSource = allowedList(cache.list.reply, listTicket);
    listFilings = new Map(cache.list.filings);
    list = readThreadList(listSource, getInventory());
  }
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
      invalidateSelection(true); notify(); return;
    }
    notify(!changed);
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
    clearCache();
    clearFacts(); listSource = null; listTicket = 0; contextSource = null;
    listFilings.clear(); filingShow = null;
    listEpoch++; selectionEpoch++; list = []; selected = null; context = null;
    entries = []; nextKey = null; initialPage = null; latestAccepted = 0; loading = false; error = ''; started = false; denied = false; openingShow = false;
    if (ownsCache()) { filings.invalidateAll(); filings.publish(); }
    notify();
  }
  function deselect() {
    clearFacts(); contextSource = null;
    filingShow = null;
    selectionEpoch++; selected = null; context = null; entries = []; nextKey = null;
    initialPage = null; latestAccepted = 0; loading = false; error = ''; started = false; denied = false; openingShow = false; notify();
  }
  function invalidateSelection(retainSelection = false, ticket) {
    // Invalidate in-flight show and timeline requests without choosing a
    // replacement. A later selection must start with a fresh show.
    if (selected) { retirePage(selected, ticket); filings.invalidate(selected); }
    filingShow = null;
    selectionEpoch++; clearFacts(); contextSource = null;
    if (!retainSelection) selected = null;
    context = null; entries = []; initialPage = null; nextKey = null; latestAccepted = 0;
    loading = false; started = false; denied = retainSelection; openingShow = false; error = 'Thread unavailable';
    filings.publish();
  }
  async function show(threadId, filingOnly = false) {
    const ticket = filings.begin(), epoch = selectionEpoch;
    const current = () => epoch === selectionEpoch && selected === threadId && !denied;
    try {
      const reply = await request({ type: 'thread_ledger.thread.show', thread_id: threadId, include_context: true }, false, filingOnly);
      const detail = { ...readThreadContext(reply, threadId, getInventory()), state: reply.state ?? null,
        canonicalThreadId: reply.canonical_thread_id ?? null, mergedInto: reply.merged_into ?? null };
      if (current()) {
        const reading = filings.observe(threadId, detail.filing, ticket, filingShow);
        if (reading !== filingShow) {
          filingShow = reading;
          contextSource = reply;
          if (context) {
            const { lane, laneState, homeLaneId, filing } = detail;
            context = { ...context, lane, laneState, homeLaneId, filing };
          }
        }
        filings.publish();
      }
      return { reply, detail };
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
    try {
      let response;
      if (requestList) {
        const result = await requestList(ticket, passive);
        ticket = result.ticket;
        if (result.error) throw result.error;
        response = result.response;
      } else response = await request({ type: 'thread_ledger.thread.list', overview: true, view: 'open_attention' }, passive);
      if (epoch !== listEpoch || (isCurrent && !isCurrent())) return;
      const reply = allowedList(response, ticket);
      const rows = readThreadList(reply, getInventory());
      const readings = new Map();
      for (const row of rows) readings.set(row.id, filings.observe(row.id, row.filing, ticket, listFilings.get(row.id)));
      for (const id of listFilings.keys()) if (!readings.has(id)) filings.observe(id, null, ticket);
      listFilings = readings;
      filings.publish();
      onAccepted?.(reply);
      const previousRow = listSource?.threads.find(row => row.thread_id === selected);
      const currentRow = reply.threads.find(row => row.thread_id === selected);
      if (selected && JSON.stringify(previousRow) !== JSON.stringify(currentRow)) clearFacts();
      listSource = reply; listTicket = ticket;
      if (ownsCache() && ticket >= cache.listTicket) {
        cache.listTicket = ticket;
        cache.list = { reply, ticket, filings: new Map(readings) };
        for (const row of rows) if (row.mergedInto || row.canonicalThreadId !== row.id || row.threadState === 'unregistered') retirePage(row.id, ticket);
        cache.publish();
      }
      // Suppress idle repaints only for polling. Even an empty initial list mounts the composer.
      if (isCurrent && !selected && !error && JSON.stringify(rows) === JSON.stringify(list)) return;
      list = rows;
      let selectedRow = selected && list.find(row => row.id === selected);
      const awaitingInitialShow = selected && !selectedRow && reply.view === 'open_attention' && openingShow;
      if (selected && !denied && !selectedRow && reply.view === 'open_attention' && !awaitingInitialShow) {
        // A filtered list is not an access decision. Require a current,
        // exact show and preserve the existing draft and timeline window.
        filingShow = null; notify(true);
        const current = selectionEpoch;
        const factsTicket = clearFacts();
        let shown;
        try { shown = await show(selected); } catch (_) {}
        if (epoch !== listEpoch || current !== selectionEpoch || (isCurrent && !isCurrent())) return;
        if (shown) {
          contextSource = shown.reply; context = selectedRow = shown.detail;
          acceptFacts(shown.reply, factsTicket);
        }
      }
      const invalid = selected && !denied && !awaitingInitialShow && (!selectedRow || selectedRow.mergedInto
        || (selectedRow.canonicalThreadId && selectedRow.canonicalThreadId !== selected)
        || selectedRow.threadState === 'unregistered');
      if (invalid) invalidateSelection(false, ticket); else error = '';
      notify();
    } catch (_) {
      if (epoch === listEpoch && (!isCurrent || isCurrent())) {
        clearCache(ticket);
        for (const id of listFilings.keys()) filings.observe(id, null, ticket);
        listFilings.clear(); filings.publish();
        list = []; listSource = null; listTicket = 0;
        if (selected) invalidateSelection(false, ticket);
        error = 'List unavailable'; notify();
      }
    }
  }
  async function loadPage(epoch, replaceCached = false) {
    if (!selected || !context || denied || openingShow || loading || (!replaceCached && started && nextKey === null)) return;
    const threadId = selected, cursor = !replaceCached && started ? nextKey.slice() : null, factsTicket = factsEpoch;
    const pageTicket = filings.begin();
    loading = true; error = ''; notify();
    try {
      const payload = { type: 'thread_ledger.timeline', thread: threadId, full: true,
        ...(cursor ? { after_key: cursor } : {}) };
      const latest = cursor ? null : ++latestRequested;
      const reply = await request(payload);
      if (epoch !== selectionEpoch || selected !== threadId) return;
      const page = readTimelinePage(reply);
      if (replaceCached) entries = [];
      merge(page.entries);
      // The decoder verifies next_key against the final source row before
      // the view reverses ledger order. Never derive it from displayed rows.
      nextKey = page.nextKey; started = true;
      if (latest !== null) { latestAccepted = latest; savePage(page, pageTicket); }
    } catch (_) { if (epoch === selectionEpoch) {
      if (factsTicket === factsEpoch) clearFacts();
      if (!replaceCached) error = 'History unavailable';
    } }
    finally { if (epoch === selectionEpoch) { loading = false; notify(); } }
  }
  async function select(threadId) {
    if (typeof threadId !== 'string' || !threadId) throw new TypeError('threadId required');
    const epoch = ++selectionEpoch;
    const factsTicket = clearFacts(); contextSource = null; filingShow = null;
    selectionTicket = filings.begin();
    selected = threadId; context = null; entries = []; initialPage = null; nextKey = null; latestAccepted = 0;
    started = false; loading = false; denied = false; error = ''; openingShow = true;
    const saved = cachedPage(threadId);
    if (saved) {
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
      notify();
      const pending = loadPage(epoch, !!saved); initialPage = pending;
      try { await pending; } finally { if (initialPage === pending) initialPage = null; }
    } catch (_) { if (epoch === selectionEpoch && selected === threadId) {
      openingShow = false;
      retirePage(threadId);
      clearFacts(); contextSource = null; context = null; entries = []; nextKey = null; started = false; loading = false;
      error = 'Thread unavailable'; notify();
    } }
  }
  async function refreshLatest({ refreshShow = false, refreshFiling = false } = {}) {
    if (!selected || !context || denied || openingShow) return;
    const threadId = selected, epoch = selectionEpoch, ticket = ++refreshEpoch;
    const current = () => epoch === selectionEpoch && selected === threadId && ticket === refreshEpoch;
    const hadFacts = context.detailFacts !== null;
    const factsTicket = clearFacts();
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
    }
  }
  function denySelection(threadId) {
    if (selected !== threadId) return;
    filings.denyBrowse(threadId);
    retirePage(threadId);
    if (ownsCache() && cache.list) {
      cache.list.filings.delete(threadId);
      cache.list = { ...cache.list, reply: allowedList(cache.list.reply, cache.list.ticket) };
      cache.publish();
    }
    invalidateSelection(true);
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
    destroy() { unsubscribe(); listEpoch++; selectionEpoch++; } };
}
module.exports = { createFixtureReadAdapter, createThreadReadCache };
