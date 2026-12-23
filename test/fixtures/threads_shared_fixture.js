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
  env.PentacleChatView = transcriptView;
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
  view = mountThreads(root, { mountDraftComposer,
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
