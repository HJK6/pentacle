'use strict';

// Fixture-only composition: there is no authenticated bridge or send path.
// Do not mount this adapter for a real viewer; the principal boundary is open.
const { mountThreads } = require('../../renderer/next/threads');
const { mountComposer } = require('../../renderer/next/composer');
const { readTimelinePage } = require('../../renderer/next/threads_read_model');

function mountSharedThreadsFixture(root, { threads, readPage, transcriptView, env = root.ownerDocument.defaultView }) {
  if (!Array.isArray(threads) || typeof readPage !== 'function'
    || typeof transcriptView?.renderTranscriptTimelineHtml !== 'function') throw new TypeError('Fixture inputs required');
  const byId = new Map(threads.map(thread => [thread.id, {
    ...thread, entries: [], nextKey: null, started: false, loadingOlder: false,
  }]));
  let disposed = false;
  const identity = entry => JSON.stringify(entry.identity);
  const rows = () => [...byId.values()].map(thread => ({
    ...thread, history: thread.entries.slice().reverse(), hasOlder: thread.started && thread.nextKey !== null,
  }));
  function renderHistory(host, entries) {
    const transcriptItems = entries.map(entry => ({
      id: identity(entry), timestamp: entry.happenedAt, timestampLabel: '', label: entry.author || '',
      text: entry.text, kind: entry.kind === 'input' ? 'USER' : entry.kind === 'event' ? 'SYSTEM' : 'ASSIST_TEXT',
      tone: entry.kind === 'input' ? 'user' : entry.kind === 'event' ? 'system' : 'assistant', isUser: entry.kind === 'input',
      displayRule: entry.kind === 'input' ? 'bubble:user' : entry.kind === 'event' ? 'activity:thread-event' : 'bubble:assistant',
      eventCase: '', provider: '', source: '', threadAuthor: entry.author,
      threadSourcePointer: entry.pointer, threadRequestId: entry.requestId,
    }));
    host.innerHTML = transcriptView.renderTranscriptTimelineHtml({ transcriptItems }, undefined,
      { allowReplies: false, allowQueuedSendNow: false, allowFailedDiscard: false });
    const metadata = new Map(entries.map(entry => [identity(entry), entry]));
    for (const row of host.querySelectorAll('[data-transcript-key]')) {
      let key;
      try { key = JSON.parse(row.getAttribute('data-transcript-key'))[1]; } catch { continue; }
      const entry = metadata.get(key);
      if (entry?.author) {
        const author = host.ownerDocument.createElement('div'); author.className = 'threads-entry-label';
        author.textContent = entry.author === 'unknown' ? 'Author unavailable' : entry.author;
        row.before(author);
      }
      const label = entry?.sourceMissing ? 'Source unavailable' : entry?.preview ? 'Preview' : '';
      if (label) {
        const note = host.ownerDocument.createElement('div'); note.className = 'threads-entry-label';
        note.textContent = label; row.after(note);
      }
    }
  }
  function mountDraftComposer(host, thread, drafts) {
    return mountComposer({ host, streamId: '', draftKey: `thread:${thread.id}`, drafts,
      draftOnly: true, placeholder: `Message ${thread.title}`, env, cc: {},
      chatStore: { sendTurn() { throw new Error('Fixture cannot send'); } } });
  }
  let view;
  async function loadPage(id) {
    const thread = byId.get(id);
    if (!thread || thread.loadingOlder || (thread.started && thread.nextKey === null)) return;
    thread.loadingOlder = true; thread.historyError = false; view.update(rows());
    const afterKey = thread.started ? thread.nextKey.slice() : null;
    try {
      const reply = await readPage({ threadId: id, afterKey });
      if (disposed || byId.get(id) !== thread) return;
      // Validate next_key against the last source row before reversing for display.
      const page = readTimelinePage(reply);
      const seen = new Set(thread.entries.map(identity));
      for (const entry of page.entries) if (!seen.has(identity(entry))) {
        seen.add(identity(entry)); thread.entries.push(entry);
      }
      thread.nextKey = page.nextKey;
      thread.started = true;
    } catch (_) {
      if (!disposed && byId.get(id) === thread) thread.historyError = true;
    } finally {
      thread.loadingOlder = false;
      if (!disposed) view.update(rows());
    }
  }
  view = mountThreads(root, { renderHistory, mountDraftComposer,
    onSelect: id => { if (!byId.get(id)?.started) void loadPage(id); },
    onOlder: id => { void loadPage(id); } });
  view.update(rows());
  return {
    loadPage,
    refresh() { if (!disposed) view.update(rows()); },
    destroy() { disposed = true; view.destroy(); byId.clear(); },
  };
}
module.exports = { mountSharedThreadsFixture };
