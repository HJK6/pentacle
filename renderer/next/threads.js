'use strict';

const { ledgerSourceId, renderedSourceRow, paintSourceMarkers } = require('./thread_sources');
const { mountThreadSummary } = require('./thread_summary_view');
const { orderThreadsByRecent } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const createFrame = typeof module !== 'undefined' ? require('./chat_frame').mountChatFrame : window.mountChatFrame;
const chatEntryKey = typeof module !== 'undefined' ? require('./thread_history').threadChatEntryKey
  : entry => JSON.stringify(entry.identity);
const setLaneHue = typeof module !== 'undefined' ? require('./thread_filing').setLaneHue
  : element => element.setAttribute('data-hue', 'neutral');

// This view consumes already-authorized thread data supplied by its owner. It
// deliberately has no transport: list/show do not establish a writable route.
function mountThreads(root, { icons, switchFrom, onFullScreen, onNavigate, onSwitch, attachTranscriptScroll, onClose = () => {}, onSelect = () => {}, onOrder, onOlder = () => {}, renderHistory, mountDraftComposer, composerNote, opening, onLink, summaryActions = {}, browseState = {}, onHistoryPosition } = {}) {
  const doc = root.ownerDocument;
  const hostClass = root.className || '';
  const rowIds = new WeakMap(), groupKeys = new WeakMap();
  const expanded = browseState.expanded ??= new Set();
  const listScroll = browseState.scroll ??= { recent: 0, lane: 0 };
  const drafts = new Map();
  const composerDrafts = new Map();
  let threads = [], selected = null, order = switchFrom ? 'recent' : (browseState.order || 'recent'), maximized = false;
  let listBody = null, tabButtons = new Map();
  let composer = null, composerHost = null, historyHost = null, historyContent = null, historyStatus = null;
  let olderControl = null, pendingHistory = null, paintedHistory = [], scrollControl;
  let historyThreadId = null, positionRestored = false;
  let currentSummary = null;
  let detailMark = null, detailTitle = null, detailSubtitle = null, summaryView = null;
  const el = (tag, cls, text) => {
    const n = doc.createElement(tag);
    n.className = cls;
    if (text != null) n.textContent = String(text);
    return n;
  };
  const button = (cls, text, action) => {
    const n = el('button', cls, text); n.type = 'button'; n.addEventListener('click', action); return n;
  };
  function mark(thread, browse = false) {
    const wrap = el('span', 'threads-mark-wrap');
    const image = el('span', 'threads-mark');
    if (browse && thread.mark && doc.createElementNS) {
      const svg = doc.createElementNS('http://www.w3.org/2000/svg', 'svg');
      svg.setAttribute('viewBox', '0 0 16 16'); svg.setAttribute('width', '16'); svg.setAttribute('height', '16');
      const path = doc.createElementNS('http://www.w3.org/2000/svg', 'path');
      path.setAttribute('d', thread.mark); path.setAttribute('fill', 'none');
      path.setAttribute('stroke', 'currentColor'); path.setAttribute('stroke-width', '1.8');
      path.setAttribute('stroke-linecap', 'round'); path.setAttribute('stroke-linejoin', 'round');
      svg.append(path); image.append(svg);
    } else if (icons?.threads) image.innerHTML = icons.threads;
    else image.textContent = '∿';
    wrap.append(image);
    if (thread.state === 'working') wrap.append(el('span', 'threads-working'));
    if (!browse && thread.state === 'ask') wrap.append(el('span', 'threads-ask', '?'));
    wrap.setAttribute('aria-hidden', 'true');
    return wrap;
  }
  function select(id, browseChoice = false) {
    selected = id;
    if (id) switchFrom = null;
    if (!id) maximized = false;
    onSelect(id); paint(); onNavigate?.(id, undefined, browseChoice);
    if (!id) onOrder?.(order);
  }
  function recentRows(items) {
    return orderThreadsByRecent(items.map(thread => ({ thread_id: thread.id,
      waiting: thread.waiting ?? undefined,
      last_visible_at: thread.lastVisibleAt ?? (Number.isFinite(thread.updatedAt) ? new Date(thread.updatedAt).toISOString() : null),
      thread,
    }))).map(item => item.thread);
  }
  function timeLabel(thread) {
    if (!Number.isFinite(thread.updatedAt)) return '';
    const minutes = Math.max(0, Math.floor((Date.now() - thread.updatedAt) / 60_000));
    if (minutes === 0) return 'now';
    if (minutes < 60) return minutes + 'm';
    if (minutes < 1440) return Math.floor(minutes / 60) + 'h';
    return Math.floor(minutes / 1440) + 'd';
  }
  function changeOrder(key) {
    if (order === key) return;
    rememberScroll();
    order = browseState.order = key;
    for (const [name, tab] of tabButtons) {
      tab.className = name === order ? 'active' : '';
      tab.setAttribute('aria-pressed', String(name === order));
    }
    paintRows(); onOrder?.(order);
  }
  function rememberScroll() {
    if (listBody && root.isConnected !== false) listScroll[order] = root.scrollTop || 0;
  }
  function rememberHistoryPosition() {
    if (!historyHost || !historyThreadId || !historyContent || !onHistoryPosition) return;
    const top = historyHost.getBoundingClientRect().top;
    const anchor = [...historyContent.querySelectorAll('[data-transcript-key]')]
      .find(row => row.getBoundingClientRect().bottom > top);
    onHistoryPosition(historyThreadId, { top: historyHost.scrollTop,
      pinned: scrollControl?.atLatest() ?? (historyHost.scrollHeight - historyHost.clientHeight - historyHost.scrollTop <= 2),
      key: anchor?.getAttribute('data-transcript-key'), offset: anchor && anchor.getBoundingClientRect().top - top });
  }
  function paintList() {
    if (switchFrom) {
      const list = require('./chat_list').mountChatList(root, { choose: select, creation: opening, emptyText: 'No threads yet.' });
      list.update(recentRows(threads).map(item => ({ id: item.id, name: item.title, selected: item.id === switchFrom,
        working: item.state === 'working', protectedRow: true })));
      return;
    }
    if (!listBody) {
      const head = el('div', 'threads-list-head');
      head.append(el('strong', '', 'Threads'));
      const tabs = el('div', 'threads-tabs');
      for (const [key, label] of [['recent', 'Recent'], ['lane', 'Lanes']]) {
        const tab = button(order === key ? 'active' : '', label, () => changeOrder(key));
        tab.setAttribute('aria-pressed', String(order === key)); tabs.append(tab); tabButtons.set(key, tab);
      }
      head.append(tabs); root.append(head);
      if (opening) root.append(opening);
      listBody = el('div', 'threads-list-body'); root.append(listBody);
    } else rememberScroll();
    paintRows();
  }
  function paintRows() {
    const focusedId = rowIds.get(doc.activeElement), focusedGroup = groupKeys.get(doc.activeElement);
    listBody.replaceChildren();
    const items = threads.slice();
    if (!items.length) listBody.append(el('p', 'threads-empty', 'No threads to show.'));
    else if (order === 'recent') {
      const recent = recentRows(items), waiting = recent.filter(thread => thread.waiting === true);
      const latest = recent.filter(thread => thread.waiting !== true);
      if (waiting.length) {
        listBody.append(el('h3', 'threads-section-title threads-needs-you', `Needs you · ${waiting.length}`));
        for (const thread of waiting) paintRow(listBody, thread, focusedId);
      }
      if (latest.length) {
        listBody.append(el('h3', 'threads-section-title', 'Latest activity'));
        for (const thread of latest) paintRow(listBody, thread, focusedId);
      }
    } else {
      const groups = new Map();
      for (const thread of items) {
        const key = thread.laneGroupKey ?? (thread.laneState === 'none' ? 'none' : 'unknown');
        if (!groups.has(key)) groups.set(key, []);
        groups.get(key).push(thread);
      }
      if (!browseState.expansionInitialized) {
        browseState.expansionInitialized = true;
        expanded.add(groups.keys().next().value);
      }
      for (const [key, entries] of groups) paintLane(key, entries, focusedId, focusedGroup);
    }
    if ((focusedId || focusedGroup) && listBody.contains && !listBody.contains(doc.activeElement))
      tabButtons.get(order)?.focus?.({ preventScroll: true });
    root.scrollTop = listScroll[order];
  }
  function paintLane(key, entries, focusedId, focusedGroup) {
    const isExpanded = expanded.has(key), waitingCount = entries.filter(thread => thread.waiting === true).length;
    const heading = button('threads-group', '', () => {
      rememberScroll();
      if (isExpanded) expanded.delete(key); else expanded.add(key);
      paintRows();
    });
    groupKeys.set(heading, key);
    heading.setAttribute('aria-expanded', String(isExpanded));
    const title = entries[0].lane || 'Lane unavailable';
    heading.setAttribute('aria-label', `${title}, ${entries.length} ${entries.length === 1 ? 'thread' : 'threads'}${waitingCount ? `, ${waitingCount} needs you` : ''}`);
    setLaneHue(heading, entries[0].hue);
    const dot = el('span', 'threads-lane-dot'); dot.setAttribute('aria-hidden', 'true');
    const counts = el('span', 'threads-group-count');
    if (waitingCount) counts.append(el('span', 'threads-needs-you', `${waitingCount} needs you · `));
    counts.append(el('span', '', String(entries.length)));
    const chevron = el('span', 'threads-group-chevron'); chevron.setAttribute('aria-hidden', 'true');
    heading.append(dot, el('span', 'threads-group-name', title), counts, chevron);
    listBody.append(heading);
    if (key === focusedGroup) heading.focus?.({ preventScroll: true });
    if (isExpanded) {
      const members = el('div', 'threads-group-rows');
      for (const thread of entries) paintRow(members, thread, focusedId);
      listBody.append(members);
    }
  }
  function paintRow(host, thread, focusedId) {
    const row = button('threads-row', '', () => select(thread.id, true));
    rowIds.set(row, thread.id);
    row.dataset.threadId = thread.id;
    const state = thread.state === 'working' ? ', working' : thread.waiting === true ? ', needs you' : '';
    row.setAttribute('aria-label', `Open ${thread.title}${state}`);
    setLaneHue(row, thread.hue);
    const body = el('span', 'threads-row-body'); body.append(el('strong', '', thread.title));
    if (thread.preview) body.append(el('span', 'threads-preview', thread.preview));
    if (order === 'recent' && thread.lane) body.append(el('span', 'threads-lane-label', thread.lane));
    if (order === 'lane' && thread.waiting === true) body.append(el('span', 'threads-waiting-label', 'Needs you'));
    row.append(mark(thread, true), body);
    const age = timeLabel(thread);
    if (age) row.append(el('span', 'threads-time', age));
    host.append(row);
    if (thread.id === focusedId) row.focus?.({ preventScroll: true });
  }
  function paintHistory(thread, preservePlace = false) {
    if (!historyHost) return;
    if (historyHost.hidden && !thread.historyRevoked) { pendingHistory = thread; return; }
    const selection = doc.defaultView?.getSelection?.();
    if (!thread.historyRevoked && selection && !selection.isCollapsed
      && (historyHost.contains(selection.anchorNode) || historyHost.contains(selection.focusNode))) {
      pendingHistory = thread;
      return;
    }
    pendingHistory = null;
    const previousTop = historyHost.scrollTop;
    const previousHeight = historyHost.scrollHeight;
    const pinned = scrollControl?.atLatest() ?? (previousHeight - historyHost.clientHeight - previousTop <= 2);
    const history = thread.history || [];
    const paintedKeys = paintedHistory.map(chatEntryKey);
    const oldIds = paintedHistory.map(entry => JSON.stringify(entry.identity));
    const newIds = history.map(entry => JSON.stringify(entry.identity));
    // The shared transcript renderer exposes a stable key on each rendered row.
    // Remember a visible row's viewport position across the repaint.
    const rows = [...(historyContent.querySelectorAll?.('[data-transcript-key]') || [])];
    const top = historyHost.getBoundingClientRect?.().top ?? 0;
    const anchor = rows.find(row => row.getBoundingClientRect().bottom > top);
    const anchorKey = anchor?.getAttribute('data-transcript-key');
    const anchorTop = anchor?.getBoundingClientRect().top;
    // A newly loaded page can disambiguate a saved subject that shared an
    // outgoing key. Keep its position using the original ledger identity.
    const anchorIndex = anchorKey ? paintedKeys.findIndex(key => JSON.stringify(['', key]) === anchorKey) : -1;
    const anchorEntry = anchorIndex >= 0 ? history[newIds.indexOf(oldIds[anchorIndex])] : null;
    olderControl.hidden = !thread.hasOlder;
    olderControl.disabled = thread.loadingOlder === true;
    if (typeof renderHistory === 'function') {
      renderHistory(historyContent, history);
    } else {
      historyContent.replaceChildren();
      for (const entry of history) {
        const kind = ['input', 'event', 'day'].includes(entry.kind) ? entry.kind : 'reply';
        const row = el('div', `threads-entry ${kind}`);
        if (entry.label) row.append(el('div', 'threads-entry-label', entry.label));
        row.append(el('div', 'threads-entry-text', entry.text || ''));
        if (entry.sourceMissing) row.append(el('div', 'threads-entry-label', 'Source unavailable'));
        else if (entry.preview) row.append(el('div', 'threads-entry-label', 'Preview'));
        historyContent.append(row);
      }
    }
    historyStatus.hidden = !thread.historyError;
    paintedHistory = history;
    paintSourceMarkers(historyContent, currentSummary, ledgerRow);
    const savedPosition = !positionRestored && thread.historyPosition;
    if (savedPosition) {
      positionRestored = true;
      historyHost.scrollTop = savedPosition.pinned ? Math.max(0, historyHost.scrollHeight - historyHost.clientHeight) : savedPosition.top;
      const retained = !savedPosition.pinned && savedPosition.key && [...historyContent.querySelectorAll('[data-transcript-key]')]
        .find(row => row.getAttribute('data-transcript-key') === savedPosition.key);
      if (retained) historyHost.scrollTop += retained.getBoundingClientRect().top - historyHost.getBoundingClientRect().top - savedPosition.offset;
    } else if (preservePlace) {
      const retainedKey = anchorEntry ? JSON.stringify(['', chatEntryKey(anchorEntry)]) : anchorKey;
      const replacement = retainedKey && [...historyContent.querySelectorAll('[data-transcript-key]')]
        .find(row => row.getAttribute('data-transcript-key') === retainedKey);
      if (pinned) historyHost.scrollTop = Math.max(0, historyHost.scrollHeight - historyHost.clientHeight);
      else if (replacement) {
        const offset = replacement.getBoundingClientRect().top - anchorTop;
        historyHost.scrollTop += offset;
      }
      else {
        // Fallback for renderers without row keys when only older rows were added.
        const first = oldIds.length ? newIds.indexOf(oldIds[0]) : -1;
        const last = oldIds.length ? newIds.indexOf(oldIds[oldIds.length - 1]) : -1;
        const prepended = first > 0 && last === newIds.length - 1;
        historyHost.scrollTop = previousTop + (prepended ? historyHost.scrollHeight - previousHeight : 0);
      }
    }
    if (scrollControl) {
      const existing = new Set(oldIds);
      const shownKeys = new Set(paintedKeys);
      const added = pinned ? 0 : history.filter((entry, index) => entry.arrived && !entry.sourceMissing
        && (entry.kind === 'input' || entry.kind === 'reply') && !existing.has(newIds[index])
        && !shownKeys.has(chatEntryKey(entry))).length;
      scrollControl.sync(savedPosition ? savedPosition.pinned : pinned, added, thread.historyRevoked);
    }
  }
  const selectionChanged = () => {
    if (pendingHistory && selected === pendingHistory.id) paintHistory(pendingHistory, true);
  };
  doc.addEventListener?.('selectionchange', selectionChanged);
  function ledgerRow(source) { return historyContent && renderedSourceRow(historyContent, '', ledgerSourceId(paintedHistory, source)); }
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
    historyThreadId = thread.id; positionRestored = false;
    links = el('div', 'threads-links'); showLinks(thread);
    detailMark = mark(thread);
    setLaneHue(detailMark, thread.hue);
    const frame = createFrame(root, { icons, subject: 'thread', leading: detailMark, tools: [links], onClose,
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
    historyHost = frame.body; historyHost.className += ' threads-history';
    historyHost.setAttribute('aria-label', 'Thread history');
    historyContent = frame.inner;
    historyHost.prepend?.(olderControl);
    historyStatus = el('div', 'threads-entry-label', 'History unavailable.');
    historyStatus.setAttribute('role', 'status');
    historyHost.append(historyStatus);
    scrollControl = attachTranscriptScroll?.(historyContent, undefined, { counted: true });
    currentSummary = thread.summary;
    paintHistory(thread);
    const compose = composerHost = frame.composerMount; compose.className += ' threads-compose';
    summaryView = mountThreadSummary(root, { body: historyHost, composer: compose, ...summaryActions, onTab(tab, filter) {
      if (tab === 'thread' && pendingHistory) paintHistory(pendingHistory, true);
      summaryActions.onTab?.(tab, filter);
    }, onOlder: () => onOlder(thread.id) });
    summaryView.update(thread);
    summaryView.setEnabled(!thread.historyRevoked);
    if (thread.historyRevoked) { compose.hidden = true; return; }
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
    rememberScroll(); rememberHistoryPosition(); listBody = null; tabButtons = new Map();
    void composer?.dispose?.(); composer = null; composerHost = null; historyHost = null; historyContent = null;
    historyStatus = null; olderControl = null; pendingHistory = null; paintedHistory = []; historyThreadId = null;
    scrollControl?.dispose(); scrollControl = null;
    detailMark = null; detailTitle = null; detailSubtitle = null; summaryView?.destroy(); summaryView = null;
    root.replaceChildren();
    const thread = threads.find(item => item.id === selected);
    root.className = `${hostClass} threads-view ${thread ? 'threads-detail' : switchFrom ? 'threads-switch' : 'threads-list'}${thread && maximized ? ' threads-maximized' : ''}`.trim();
    if (thread) paintThread(thread); else { selected = null; maximized = false; paintList(); }
  }
  return {
    rememberHistoryPosition,
    updateSummary(model) { currentSummary = model.summary; summaryView?.update(model); if (historyContent) paintSourceMarkers(historyContent, currentSummary, ledgerRow); },
    jumpSource(source, control, valid) { const id = selected; return control.jump(() => ledgerRow(source), () => !!id && selected === id && valid()); },
    open(id) {
      if (threads.some(row => row.id === id)) select(id);
    },
    update(value, { filingOnly = false } = {}) {
      threads = Array.isArray(value) ? value.slice() : [];
      const current = threads.find(item => item.id === selected);
      if (current && historyHost) {
        setLaneHue(detailMark, current.hue);
        if (detailTitle) detailTitle.textContent = current.title || '';
        if (detailSubtitle) {
          detailSubtitle.textContent = current.subtitle || current.lane || '';
          detailSubtitle.hidden = !detailSubtitle.textContent;
        }
        if (filingOnly) return;
        currentSummary = current.summary;
        summaryView?.setEnabled(!current.historyRevoked);
        summaryView?.update(current);
        showLinks(current);
        if (current.historyRevoked && composerHost) {
          void composer?.dispose?.(); composer = null;
          composerHost.replaceChildren();
          composerHost.hidden = true;
        }
        paintHistory(current, true);
      } else if (!selected && !switchFrom && listBody) paintList();
      else if (!filingOnly) paint();
    },
    destroy() {
      rememberScroll(); rememberHistoryPosition();
      summaryView?.destroy();
      scrollControl?.dispose();
      const cleanup = composer?.dispose?.(); doc.removeEventListener?.('selectionchange', selectionChanged);
      drafts.clear(); composerDrafts.clear(); threads = []; selected = null; root.replaceChildren();
      return cleanup;
    },
  };
}
if (typeof module !== 'undefined') module.exports = { mountThreads };
else window.mountThreads = mountThreads;
