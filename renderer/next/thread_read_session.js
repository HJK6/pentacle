'use strict';
// Injected read-side session: no web bridge, storage, identity, or send path.
// Do not expose to a live viewer without an approved principal-bound bridge.
const { readThreadList, readThreadContext, readTimelinePage } = require('./threads_read_model');
function createFixtureReadAdapter({ request, onChange = () => {}, getInventory = () => ({}) }) {
  if (typeof request !== 'function') throw new TypeError('fixture request required');
  let listEpoch = 0, selectionEpoch = 0;
  let list = [], selected = null, context = null, entries = [], nextKey = null;
  let initialPage = null;
  let loading = false, error = '', started = false;
  const id = item => JSON.stringify(item.identity);
  const compare = (a, b) => {
    if (a.happenedAt !== b.happenedAt) return a.happenedAt > b.happenedAt ? -1 : 1;
    for (const field of ['subjectId', 'subjectKind', 'subjectStream']) {
      if (a[field] !== b[field]) return a[field] < b[field] ? -1 : 1;
    }
    return 0;
  };
  function merge(rows) {
    const byId = new Map(entries.map(row => [id(row), row]));
    for (const row of rows) byId.set(id(row), row);
    entries = [...byId.values()].sort(compare);
  }
  function state() {
    return { list: list.map(row => ({ ...row })), selected, context: context && { ...context },
      history: entries.slice().reverse().map(row => ({ ...row, identity: row.identity.slice() })),
      nextKey: nextKey && nextKey.slice(), loading, error, started };
  }
  const notify = () => onChange(state());
  function clear() {
    listEpoch++; selectionEpoch++; list = []; selected = null; context = null;
    entries = []; nextKey = null; loading = false; error = ''; started = false; notify();
  }
  function deselect() {
    selectionEpoch++; selected = null; context = null; entries = []; nextKey = null;
    loading = false; error = ''; started = false; notify();
  }
  function invalidateSelection() {
    // Invalidate in-flight show and timeline requests without choosing a
    // replacement. A later selection must start with a fresh show.
    selectionEpoch++; selected = null; context = null; entries = [];
    nextKey = null; loading = false; started = false; error = 'Thread unavailable';
  }
  async function show(threadId) {
    const reply = await request({ type: 'thread_ledger.thread.show', thread_id: threadId, include_context: true });
    return { ...readThreadContext(reply, threadId, getInventory()), state: reply.state ?? null,
      canonicalThreadId: reply.canonical_thread_id ?? null, mergedInto: reply.merged_into ?? null };
  }
  async function loadList({ isCurrent, onAccepted } = {}) {
    const epoch = ++listEpoch;
    try {
      const reply = await request({ type: 'thread_ledger.thread.list', overview: true, view: 'open_attention' });
      if (epoch !== listEpoch || (isCurrent && !isCurrent())) return;
      const decoded = readThreadList(reply, getInventory());
      onAccepted?.(reply);
      const rows = decoded.map((row, index) => ({ ...row,
        canonicalThreadId: reply.threads[index].canonical_thread_id ?? null,
        mergedInto: reply.threads[index].merged_into ?? null }));
      // Suppress idle repaints only for polling. Even an empty initial list mounts the composer.
      if (isCurrent && !selected && !error && JSON.stringify(rows) === JSON.stringify(list)) return;
      list = rows;
      let selectedRow = selected && list.find(row => row.id === selected);
      if (selected && !selectedRow && reply.view === 'open_attention') {
        // A filtered list is not an access decision. Require a current,
        // exact show and preserve the existing draft and timeline window.
        const current = selectionEpoch;
        let detail;
        try { detail = await show(selected); } catch (_) {}
        if (epoch !== listEpoch || current !== selectionEpoch) return;
        if (detail) context = selectedRow = detail;
      }
      const invalid = selected && (!selectedRow || selectedRow.mergedInto
        || (selectedRow.canonicalThreadId && selectedRow.canonicalThreadId !== selected)
        || selectedRow.threadState === 'unregistered');
      if (invalid) invalidateSelection(); else error = '';
      notify();
    } catch (_) {
      if (epoch === listEpoch && (!isCurrent || isCurrent())) {
        list = [];
        if (selected) invalidateSelection();
        error = 'List unavailable'; notify();
      }
    }
  }
  async function loadPage(epoch) {
    if (!selected || !context || loading || (started && nextKey === null)) return;
    const threadId = selected, cursor = started ? nextKey.slice() : null;
    loading = true; error = ''; notify();
    try {
      const payload = { type: 'thread_ledger.timeline', thread: threadId, full: true,
        ...(cursor ? { after_key: cursor } : {}) };
      const reply = await request(payload);
      if (epoch !== selectionEpoch || selected !== threadId) return;
      const page = readTimelinePage(reply);
      merge(page.entries);
      // The decoder verifies next_key against the final source row before
      // the view reverses ledger order. Never derive it from displayed rows.
      nextKey = page.nextKey; started = true;
    } catch (_) { if (epoch === selectionEpoch) error = 'History unavailable'; }
    finally { if (epoch === selectionEpoch) { loading = false; notify(); } }
  }
  async function select(threadId) {
    if (typeof threadId !== 'string' || !threadId) throw new TypeError('threadId required');
    const epoch = ++selectionEpoch;
    selected = threadId; context = null; entries = []; nextKey = null; started = false; loading = false; error = ''; notify();
    try {
      const detail = await show(threadId);
      if (epoch !== selectionEpoch || selected !== threadId) return;
      context = detail;
      // Preserve the selected identity. No silent switch to a merge survivor.
      if (context.mergedInto || (context.canonicalThreadId && context.canonicalThreadId !== threadId)
        || context.state === 'unregistered') {
        context = null; entries = []; nextKey = null; started = false; loading = false;
        error = 'Thread unavailable'; notify(); return;
      }
      notify();
      const pending = loadPage(epoch); initialPage = pending;
      try { await pending; } finally { if (initialPage === pending) initialPage = null; }
    } catch (_) { if (epoch === selectionEpoch && selected === threadId) {
      context = null; entries = []; nextKey = null; started = false; loading = false;
      error = 'Thread unavailable'; notify();
    } }
  }
  async function refreshLatest() {
    if (!selected || !context) return;
    const threadId = selected, epoch = selectionEpoch;
    try {
      // An initial read and a refresh must establish one continuous window.
      if (initialPage) await initialPage;
      if (epoch !== selectionEpoch || selected !== threadId) return;
      // Publish only a complete bridge between the latest and loaded windows.
      const known = new Set(entries.map(id)), fresh = [], cursors = new Set();
      let cursor = null, firstPage = null;
      do {
        const reply = await request({ type: 'thread_ledger.timeline', thread: threadId, full: true,
          ...(cursor ? { after_key: cursor } : {}) });
        if (epoch !== selectionEpoch || selected !== threadId) return;
        const page = readTimelinePage(reply);
        if (!firstPage) firstPage = page;
        fresh.push(...page.entries);
        if (!known.size || page.entries.some(row => known.has(id(row))) || !page.nextKey) break;
        const token = JSON.stringify(page.nextKey);
        if (cursors.has(token)) throw new Error('Timeline cursor did not advance');
        cursors.add(token); cursor = page.nextKey;
      } while (true);
      merge(fresh);
      // A successful empty initial load has no older cursor to preserve.
      if (!started || !known.size) { nextKey = firstPage.nextKey; started = true; }
      error = ''; notify();
    } catch (_) { if (epoch === selectionEpoch) { error = 'History unavailable'; notify(); } }
  }
  return { loadList, select, deselect, loadOlder: () => loadPage(selectionEpoch), refreshLatest, clear, snapshot: state };
}
module.exports = { createFixtureReadAdapter };
