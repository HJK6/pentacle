'use strict';

// This view consumes already-authorized thread data supplied by its owner. It
// deliberately has no transport: list/show do not establish a writable route.
function mountThreads(root, { onClose = () => {}, onSelect = () => {}, onOlder = () => {}, renderHistory, mountDraftComposer, composerNote, opening, onLink } = {}) {
  const doc = root.ownerDocument;
  const hostClass = root.className || '';
  const drafts = new Map();
  const composerDrafts = new Map();
  let threads = [], selected = null, order = 'lane', maximized = false;
  let composer = null, historyHost = null, historyContent = null, olderControl = null, pendingHistory = null;
  let paintedHistory = [];
  let detailTitle = null, detailSubtitle = null;
  const hues = new Set(['violet', 'orange', 'ice', 'magenta', 'blue', 'bronze', 'purple', 'rose']);
  const hue = thread => hues.has(thread.hue) ? thread.hue : 'neutral';
  const el = (tag, cls, text) => {
    const n = doc.createElement(tag);
    n.className = cls;
    if (text != null) n.textContent = String(text);
    return n;
  };
  const button = (cls, text, action) => {
    const n = el('button', cls, text); n.type = 'button'; n.addEventListener('click', action); return n;
  };
  function mark(thread, large = false) {
    const wrap = el('span', 'threads-mark-wrap');
    wrap.append(el('span', `threads-mark${large ? ' large' : ''}`, thread.mark || '∿'));
    if (thread.state === 'working') wrap.append(el('span', 'threads-working'));
    if (thread.state === 'ask') wrap.append(el('span', 'threads-ask', '?'));
    wrap.setAttribute('aria-hidden', 'true');
    return wrap;
  }
  function select(id) {
    selected = id;
    if (!id) maximized = false;
    onSelect(id); paint();
  }
  function paintList() {
    const head = el('div', 'threads-list-head');
    head.append(el('strong', '', 'Threads'));
    const tabs = el('div', 'threads-tabs');
    for (const [key, label] of [['lane', 'By lane'], ['recent', 'Recent']]) {
      const tab = button(order === key ? 'active' : '', label, () => { order = key; paint(); });
      tab.setAttribute('aria-pressed', String(order === key)); tabs.append(tab);
    }
    head.append(tabs); root.append(head);
    if (opening) root.append(opening);
    if (!threads.length) { root.append(el('p', 'threads-empty', 'No threads to show.')); return; }
    const items = threads.slice();
    if (order === 'recent') items.sort((a, b) => {
      const waiting = Number(b.waiting === true) - Number(a.waiting === true);
      if (waiting) return waiting;
      const aTime = Number.isFinite(a.updatedAt) ? a.updatedAt : Number.NEGATIVE_INFINITY;
      const bTime = Number.isFinite(b.updatedAt) ? b.updatedAt : Number.NEGATIVE_INFINITY;
      if (aTime !== bTime) return bTime > aTime ? 1 : -1;
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    });
    const groups = new Map();
    for (const thread of items) {
      const group = order === 'recent' ? '' : (thread.lane || 'No lane');
      if (!groups.has(group)) groups.set(group, []);
      groups.get(group).push(thread);
    }
    for (const [group, entries] of groups) {
      if (group) root.append(el('div', 'threads-group', group));
      for (const thread of entries) {
        const row = button('threads-row', '', () => select(thread.id));
        const state = thread.state === 'working' ? ', working' : thread.state === 'ask' ? ', needs you' : '';
        row.setAttribute('aria-label', `Open ${thread.title}${state}`);
        row.setAttribute('data-hue', hue(thread));
        const body = el('span', 'threads-row-body'); body.append(el('strong', '', thread.title), el('span', '', thread.preview || ''));
        row.append(mark(thread), body, el('span', 'threads-time', thread.timeLabel || '')); root.append(row);
      }
    }
  }
  function paintHistory(thread, preservePlace = false) {
    if (!historyHost) return;
    const selection = doc.defaultView?.getSelection?.();
    if (selection && !selection.isCollapsed && historyHost.contains(selection.anchorNode)) {
      pendingHistory = thread;
      return;
    }
    pendingHistory = null;
    const previousTop = historyHost.scrollTop;
    const previousHeight = historyHost.scrollHeight;
    const pinned = previousHeight - historyHost.clientHeight - previousTop <= 2;
    const oldIds = paintedHistory.map(entry => JSON.stringify(entry.identity));
    const newIds = (thread.history || []).map(entry => JSON.stringify(entry.identity));
    // The shared transcript renderer exposes a stable key on each rendered row.
    // Remember a visible row's viewport position across the repaint.
    const rows = [...(historyContent.querySelectorAll?.('[data-transcript-key]') || [])];
    const top = historyHost.getBoundingClientRect?.().top ?? 0;
    const anchor = rows.find(row => row.getBoundingClientRect().bottom > top);
    const anchorKey = anchor?.getAttribute('data-transcript-key');
    const anchorTop = anchor?.getBoundingClientRect().top;
    if (typeof renderHistory === 'function') {
      renderHistory(historyContent, thread.history || []);
    } else {
      historyContent.replaceChildren();
      for (const entry of thread.history || []) {
        const kind = ['input', 'event', 'day'].includes(entry.kind) ? entry.kind : 'reply';
        const row = el('div', `threads-entry ${kind}`);
        if (entry.label) row.append(el('div', 'threads-entry-label', entry.label));
        row.append(el('div', 'threads-entry-text', entry.text || ''));
        if (entry.sourceMissing) row.append(el('div', 'threads-entry-label', 'Source unavailable'));
        else if (entry.preview) row.append(el('div', 'threads-entry-label', 'Preview'));
        historyContent.append(row);
      }
    }
    if (thread.historyError) historyContent.append(el('div', 'threads-entry-label', 'History unavailable.'));
    paintedHistory = (thread.history || []).slice();
    if (preservePlace) {
      const replacement = anchorKey && [...(historyContent.querySelectorAll?.('[data-transcript-key]') || [])]
        .find(row => row.getAttribute('data-transcript-key') === anchorKey);
      if (pinned) historyHost.scrollTop = Math.max(0, historyHost.scrollHeight - historyHost.clientHeight);
      else if (replacement) historyHost.scrollTop = previousTop + replacement.getBoundingClientRect().top - anchorTop;
      else {
        // Fallback for renderers without row keys when only older rows were added.
        const first = oldIds.length ? newIds.indexOf(oldIds[0]) : -1;
        const last = oldIds.length ? newIds.indexOf(oldIds[oldIds.length - 1]) : -1;
        const prepended = first > 0 && last === newIds.length - 1;
        historyHost.scrollTop = previousTop + (prepended ? historyHost.scrollHeight - previousHeight : 0);
      }
    }
  }
  const selectionChanged = () => {
    if (pendingHistory && selected === pendingHistory.id) paintHistory(pendingHistory, true);
  };
  doc.addEventListener?.('selectionchange', selectionChanged);
  let links;
  function showLinks(thread) {
    links.replaceChildren();
    if (thread.linkedFrom && threads.some(row => row.id === thread.linkedFrom))
      links.append(button('', 'Open source', () => select(thread.linkedFrom)));
    if (thread.canLink && onLink) links.append(button('', 'New linked thread', async () => {
      if (await onLink(thread.id) && selected === thread.id) select(null);
    }));
    links.hidden = !links.childElementCount;
  }
  function paintThread(thread) {
    const head = el('header', 'threads-detail-head');
    head.append(button('threads-back', '‹', () => select(null)));
    const title = el('div', 'threads-title'); detailTitle = el('strong', '', thread.title);
    detailSubtitle = el('span', '', thread.subtitle || thread.lane || ''); title.append(detailTitle, detailSubtitle);
    const expand = button('threads-expand', '⛶', () => { maximized = !maximized; paint(); });
    expand.setAttribute('aria-label', maximized ? 'Restore thread' : 'Maximize thread');
    expand.setAttribute('aria-pressed', String(maximized));
    head.append(mark(thread, true), title, expand, button('threads-close', '×', () => { selected = null; maximized = false; onClose(); paint(); })); root.append(head);
    links = el('div', 'threads-links'); root.append(links); showLinks(thread);
    olderControl = button('threads-older', 'Load earlier messages', () => onOlder(thread.id));
    olderControl.hidden = !thread.hasOlder;
    olderControl.disabled = thread.loadingOlder === true;
    root.append(olderControl);
    historyHost = el('div', 'threads-history'); historyHost.setAttribute('aria-label', 'Thread history');
    historyContent = el('div', 'thread-inner'); historyHost.append(historyContent);
    root.append(historyHost); paintHistory(thread);
    // Drafts stay attached to their selected thread. No append path is exposed
    // until the service supplies an accepted audience and writable projection.
    const compose = el('div', 'threads-compose');
    if (typeof mountDraftComposer === 'function') {
      root.append(compose);
      composer = mountDraftComposer(compose, thread, composerDrafts);
      const note = composerNote === undefined ? 'Sending is unavailable.' : composerNote;
      if (note) compose.append(el('span', 'threads-compose-note', note));
      return;
    }
    const input = el('textarea', '', ''); input.placeholder = `Message ${thread.title}`;
    input.setAttribute('aria-label', `Draft for ${thread.title}`); input.value = drafts.get(thread.id) || '';
    input.addEventListener('input', () => drafts.set(thread.id, input.value));
    compose.append(input, el('span', 'threads-compose-note', 'Sending is unavailable.')); root.append(compose);
  }
  function paint() {
    void composer?.dispose?.(); composer = null; historyHost = null; historyContent = null; olderControl = null; pendingHistory = null; paintedHistory = [];
    detailTitle = null; detailSubtitle = null;
    root.replaceChildren();
    const thread = threads.find(item => item.id === selected);
    root.className = `${hostClass} threads-view ${thread ? 'threads-detail' : 'threads-list'}${thread && maximized ? ' threads-maximized' : ''}`.trim();
    root.setAttribute('data-hue', thread ? hue(thread) : 'neutral');
    if (thread) paintThread(thread); else { selected = null; maximized = false; paintList(); }
  }
  return {
    update(value) {
      threads = Array.isArray(value) ? value.slice() : [];
      const current = threads.find(item => item.id === selected);
      if (current && historyHost) {
        root.setAttribute('data-hue', hue(current));
        if (detailTitle) detailTitle.textContent = current.title || '';
        if (detailSubtitle) detailSubtitle.textContent = current.subtitle || current.lane || '';
        showLinks(current);
        if (olderControl) { olderControl.hidden = !current.hasOlder; olderControl.disabled = current.loadingOlder === true; }
        paintHistory(current, true);
      } else paint();
    },
    destroy() {
      const cleanup = composer?.dispose?.(); doc.removeEventListener?.('selectionchange', selectionChanged);
      drafts.clear(); composerDrafts.clear(); threads = []; selected = null; root.replaceChildren();
      return cleanup;
    },
  };
}
if (typeof module !== 'undefined') module.exports = { mountThreads };
else window.mountThreads = mountThreads;
