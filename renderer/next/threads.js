'use strict';

const createFrame = typeof module !== 'undefined' ? require('./chat_frame').mountChatFrame : window.mountChatFrame;

// This view consumes already-authorized thread data supplied by its owner. It
// deliberately has no transport: list/show do not establish a writable route.
function mountThreads(root, { icons, switchFrom, onFullScreen, onNavigate, onSwitch, attachTranscriptScroll, onClose = () => {}, onSelect = () => {}, onOrder, onOlder = () => {}, renderHistory, mountDraftComposer, composerNote, opening, onLink } = {}) {
  const doc = root.ownerDocument;
  const hostClass = root.className || '';
  const drafts = new Map();
  const composerDrafts = new Map();
  let threads = [], selected = null, order = switchFrom ? 'recent' : 'lane', maximized = false;
  let composer = null, historyHost = null, historyContent = null, olderControl = null, pendingHistory = null;
  let paintedHistory = [], detachScroll;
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
  function mark(thread) {
    const wrap = el('span', 'threads-mark-wrap');
    const image = el('span', 'threads-mark');
    if (icons?.threads) image.innerHTML = icons.threads;
    else image.textContent = thread.mark || '∿';
    wrap.append(image);
    if (thread.state === 'working') wrap.append(el('span', 'threads-working'));
    if (thread.state === 'ask') wrap.append(el('span', 'threads-ask', '?'));
    wrap.setAttribute('aria-hidden', 'true');
    return wrap;
  }
  function select(id) {
    selected = id;
    if (id) switchFrom = null;
    if (!id) maximized = false;
    onSelect(id); paint(); onNavigate?.(id);
    if (!id) onOrder?.(order);
  }
  function paintList() {
    const items = threads.slice();
    if (order === 'recent') items.sort((a, b) => {
      const waiting = Number(b.waiting === true) - Number(a.waiting === true);
      if (waiting) return waiting;
      const aTime = Number.isFinite(a.updatedAt) ? a.updatedAt : Number.NEGATIVE_INFINITY;
      const bTime = Number.isFinite(b.updatedAt) ? b.updatedAt : Number.NEGATIVE_INFINITY;
      if (aTime !== bTime) return bTime > aTime ? 1 : -1;
      return a.id < b.id ? -1 : a.id > b.id ? 1 : 0;
    });
    if (switchFrom) {
      const list = require('./chat_list').mountChatList(root, { choose: select, creation: opening, emptyText: 'No threads yet.' });
      list.update(items.map(item => ({ id: item.id, name: item.title, selected: item.id === switchFrom,
        working: item.state === 'working', protectedRow: true })));
      return;
    }
    // Only list rows follow the opening composer. Keep it mounted during
    // refresh so typing, selection and focus survive changes in activity.
    if (opening?.parentNode === root) {
      while (opening.nextSibling) opening.nextSibling.remove();
    } else {
      paintListHeader();
    }
    paintRows(items);
  }
  function paintListHeader() {
    const head = el('div', 'threads-list-head');
    head.append(el('strong', '', 'Threads'));
    const tabs = el('div', 'threads-tabs');
    for (const [key, label] of [['lane', 'By lane'], ['recent', 'Recent']]) {
      const tab = button(order === key ? 'active' : '', label, () => { order = key; paint(); onOrder?.(order); });
      tab.setAttribute('aria-pressed', String(order === key)); tabs.append(tab);
    }
    head.append(tabs); root.append(head);
    if (opening) root.append(opening);
  }
  function paintRows(items) {
    if (!threads.length) { root.append(el('p', 'threads-empty', 'No threads to show.')); return; }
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
    if (selection && !selection.isCollapsed && (historyHost.contains(selection.anchorNode) || historyHost.contains(selection.focusNode))) {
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
    if (thread.canLink && onLink) {
      const link = button('icon-button', '', async () => {
        if (await onLink(thread.id) && selected === thread.id) select(null);
      });
      link.title = 'New linked thread';
      link.setAttribute('aria-label', link.title);
      link.innerHTML = '<svg aria-hidden="true" width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round"><circle cx="6" cy="5" r="2"/><circle cx="6" cy="19" r="2"/><path d="M6 7v10m0-2c0-7 12 0 12-7m-3-3h6m-3-3v6"/></svg>';
      links.append(link);
    }
    links.hidden = !links.childElementCount;
  }
  function paintThread(thread) {
    links = el('div', 'threads-links'); showLinks(thread);
    const frame = createFrame(root, { icons, subject: 'thread', leading: mark(thread), tools: [links], onClose,
      onSwitch: event => { event.stopPropagation?.(); if (onSwitch) onSwitch(thread.id, frame.title); else select(null); },
      onFullScreen: onFullScreen || (() => { maximized = !maximized; paint(); }) });
    frame.title.className += ' threads-back';
    detailTitle = frame.titleName;
    detailTitle.textContent = thread.title;
    detailSubtitle = frame.subtitle;
    detailSubtitle.textContent = thread.subtitle || thread.lane || '';
    detailSubtitle.hidden = !detailSubtitle.textContent;
    if (!icons) {
      frame.fullButton.textContent = '⛶';
      frame.closeButton.textContent = '×';
      frame.fullButton.setAttribute('aria-label', maximized ? 'Restore thread' : 'Maximize thread');
    }
    olderControl = button('next-history-earlier threads-older', 'Show earlier messages', () => onOlder(thread.id));
    olderControl.hidden = !thread.hasOlder;
    olderControl.disabled = thread.loadingOlder === true;
    historyHost = frame.body; historyHost.className += ' threads-history';
    historyHost.setAttribute('aria-label', 'Thread history');
    historyContent = frame.inner;
    historyHost.prepend?.(olderControl);
    detachScroll = attachTranscriptScroll?.(historyContent);
    paintHistory(thread);
    const compose = frame.composerMount; compose.className += ' threads-compose';
    if (typeof mountDraftComposer === 'function') {
      composer = mountDraftComposer(compose, thread, composerDrafts);
      const note = composerNote === undefined ? 'Sending is unavailable.' : composerNote;
      if (note) compose.append(el('span', 'threads-compose-note', note));
      return;
    }
    const input = el('textarea', '', ''); input.placeholder = `Message ${thread.title}`;
    input.setAttribute('aria-label', `Draft for ${thread.title}`); input.value = drafts.get(thread.id) || '';
    input.addEventListener('input', () => drafts.set(thread.id, input.value));
    compose.append(input, el('span', 'threads-compose-note', 'Sending is unavailable.'));
  }
  function paint() {
    void composer?.dispose?.(); composer = null; historyHost = null; historyContent = null; olderControl = null; pendingHistory = null; paintedHistory = [];
    detachScroll?.(); detachScroll = null;
    detailTitle = null; detailSubtitle = null;
    root.replaceChildren();
    const thread = threads.find(item => item.id === selected);
    root.className = `${hostClass} threads-view ${thread ? 'threads-detail' : switchFrom ? 'threads-switch' : 'threads-list'}${thread && maximized ? ' threads-maximized' : ''}`.trim();
    root.setAttribute('data-hue', thread ? hue(thread) : 'neutral');
    if (thread) paintThread(thread); else { selected = null; maximized = false; paintList(); }
  }
  return {
    open(id) {
      if (threads.some(row => row.id === id)) select(id);
    },
    update(value) {
      threads = Array.isArray(value) ? value.slice() : [];
      const current = threads.find(item => item.id === selected);
      if (current && historyHost) {
        root.setAttribute('data-hue', hue(current));
        if (detailTitle) detailTitle.textContent = current.title || '';
        if (detailSubtitle) {
          detailSubtitle.textContent = current.subtitle || current.lane || '';
          detailSubtitle.hidden = !detailSubtitle.textContent;
        }
        showLinks(current);
        if (olderControl) { olderControl.hidden = !current.hasOlder; olderControl.disabled = current.loadingOlder === true; }
        paintHistory(current, true);
      } else if (!selected && !switchFrom && opening?.parentNode === root) paintList();
      else paint();
    },
    destroy() {
      detachScroll?.();
      const cleanup = composer?.dispose?.(); doc.removeEventListener?.('selectionchange', selectionChanged);
      drafts.clear(); composerDrafts.clear(); threads = []; selected = null; root.replaceChildren();
      return cleanup;
    },
  };
}
if (typeof module !== 'undefined') module.exports = { mountThreads };
else window.mountThreads = mountThreads;
