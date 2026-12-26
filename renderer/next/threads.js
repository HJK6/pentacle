'use strict';

const { mountChat, threadMarkSvg } = require('./chat');
const { mountAllPending } = require('./thread_review_view');
const { pendingDecisions } = require('./thread_review');
const { mountThreadStatus } = require('./thread_summary_view');
const { orderThreadsByRecent } = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const createFrame = typeof module !== 'undefined' ? require('./chat_frame').mountChatFrame : window.mountChatFrame;
const setLaneHue = typeof module !== 'undefined' ? require('./thread_filing').setLaneHue
  : element => element.setAttribute('data-hue', 'neutral');

// This view consumes already-authorized thread data supplied by its owner. It
// deliberately has no transport: list/show do not establish a writable route.
function mountThreads(root, { questionController, icons, switchFrom, onFullScreen, onNavigate, onSwitch, attachTranscriptScroll, onClose = () => {}, onSelect = () => {}, onOrder, onOlder = () => {}, conversation = {}, mountDraftComposer, composerNote, opening, onLink, summaryActions = {}, browseState = {}, onHistoryPosition } = {}) {
  const doc = root.ownerDocument;
  const hostClass = root.className || '';
  const rowIds = new WeakMap(), groupKeys = new WeakMap();
  const expanded = browseState.expanded ??= new Set();
  const listScroll = browseState.scroll ??= { recent: 0, lane: 0 };
  const composerDrafts = new Map();
  let threads = [], selected = null, order = switchFrom ? 'recent' : (browseState.order || 'recent'), maximized = false;
  let pending = null, pendingButton = null, pendingQuestion = null, notice = '';
  let listBody = null, tabButtons = new Map();
  let composer = null, composerHost = null, historyHost = null, historyChat = null;
  let historyThreadId = null;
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
  function mark(thread) {
    const wrap = el('span', 'threads-mark-wrap');
    const image = el('span', 'threads-mark');
    if (thread.mark) {
      image.append(threadMarkSvg(doc, thread.mark));
    } else if (icons?.threads) image.innerHTML = icons.threads;
    else image.textContent = '∿';
    wrap.append(image);
    if (thread.state === 'working') wrap.append(el('span', 'threads-working'));
    wrap.setAttribute('aria-hidden', 'true');
    return wrap;
  }
  function select(id, browseChoice = false) {
    selected = id;
    if (id) switchFrom = null;
    if (!id) { maximized = false; pendingQuestion = null; }
    onSelect(id); paint(); onNavigate?.(id, undefined, browseChoice);
    if (!id) onOrder?.(order);
  }
  function decisions() {
    return pendingDecisions(recentRows(threads), questionController?.()?.getSnapshot?.());
  }
  function openPending() {
    rememberScroll(); rememberHistoryPosition();
    pendingQuestion = null; selected = null;
    onSelect(null);
    paint(true);
    onNavigate?.(null, undefined, true, true);
    onOrder?.(order);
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
    if (historyChat && historyThreadId && onHistoryPosition)
      onHistoryPosition(historyThreadId, historyChat.position());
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
      const heading = el('div', 'threads-list-heading');
      pendingButton = button('threads-review-link', '', openPending);
      heading.append(el('strong', '', 'Threads'), pendingButton);
      head.append(heading);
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
    const { needs, review } = decisions();
    const enabled = !!questionController?.() && items.some(thread => thread.rolling);
    pendingButton.hidden = !enabled;
    pendingButton.textContent = 'All pending · ' + (needs.length + review.length) + ' ›';
    if (!items.length) listBody.append(el('p', 'threads-empty', 'No threads to show.'));
    else if (order === 'recent') {
      const recent = recentRows(items);
      const questions = new Map();
      for (const item of needs) if (!questions.has(item.thread.id)) questions.set(item.thread.id, item.title);
      const waiting = recent.filter(thread => enabled ? questions.has(thread.id) : thread.waiting === true);
      const featured = new Set(waiting);
      if (waiting.length) {
        listBody.append(el('h3', 'threads-section-title threads-needs-you', 'Needs you · ' + (enabled ? needs.length : waiting.length)));
        for (const thread of waiting) paintRow(listBody, thread, focusedId, questions.get(thread.id));
      }
      if (review.length) {
        listBody.append(el('h3', 'threads-section-title', 'Review · ' + review.length + (review.length > 2 ? ' · Showing 2' : '')));
        for (const { thread, proposal } of review.slice(0, 2)) {
          featured.add(thread);
          const action = proposal.question.envelope.options.find(option => option.value === 'approve');
          paintRow(listBody, thread, focusedId, action.label + ' · ' + proposal.reason);
        }
      }
      const latest = recent.filter(thread => !featured.has(thread));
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
  function paintRow(host, thread, focusedId, preview = thread.rolling?.hold ? 'On hold' : thread.preview) {
    const row = button('threads-row', '', () => select(thread.id, true));
    rowIds.set(row, thread.id);
    row.dataset.threadId = thread.id;
    const state = thread.state === 'working' ? ', working' : thread.waiting === true ? ', needs you' : '';
    row.setAttribute('aria-label', `Open ${thread.title}${state}`);
    setLaneHue(row, thread.hue);
    const body = el('span', 'threads-row-body'); body.append(el('strong', '', thread.title));
    if (preview) body.append(el('span', 'threads-preview', preview));
    if (order === 'recent' && thread.lane) body.append(el('span', 'threads-lane-label', thread.lane));
    if (order === 'lane' && thread.waiting === true) body.append(el('span', 'threads-waiting-label', 'Needs you'));
    row.append(mark(thread), body);
    const age = timeLabel(thread);
    if (age) row.append(el('span', 'threads-time', age));
    host.append(row);
    if (thread.id === focusedId) row.focus?.({ preventScroll: true });
  }
  let links;
  function showLinks(thread) {
    links.replaceChildren();
    if (thread.combined) {
      const { title, open } = thread.combined;
      links.append(button('', 'Open ' + title, open));
    }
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
    historyThreadId = thread.id;
    historyHost = frame.body; historyHost.className += ' threads-history';
    historyHost.setAttribute('aria-label', 'Thread history');
    historyChat = mountChat(frame.inner, {
      source: { threadId: thread.id },
      actions: { ...conversation.actions, older: () => onOlder(thread.id) },
      extras: conversation.extras,
    });
    historyChat.setScroll(attachTranscriptScroll?.(frame.inner, undefined, { counted: true }));
    historyChat.ledger(thread, false, thread.historyPosition);
    historyChat.setQuestions(questionController?.(), { threadId: thread.id, questions: thread.questions, review: thread.review, verify: summaryActions.verifyQuestion });
    const compose = composerHost = frame.composerMount; compose.className += ' threads-compose';
    summaryView = mountThreadStatus(root, { head: frame.head, body: historyHost, ...summaryActions, onOlder: () => onOlder(thread.id) });
    summaryView.update(thread);
    summaryView.setEnabled(!thread.historyRevoked);
    if (thread.historyRevoked) { compose.hidden = true; return; }
    if (typeof mountDraftComposer === 'function') {
      composer = mountDraftComposer(compose, thread, composerDrafts, historyChat);
      const note = composerNote === undefined ? 'Sending is unavailable.' : composerNote;
      if (note) compose.append(el('span', 'threads-compose-note', note));
      return;
    }
    composer = historyChat.compose({ host: compose, streamId: '', draftKey: `thread:${thread.id}`, drafts: composerDrafts,
      draftOnly: true, placeholder: `Message ${thread.title}`, env: doc.defaultView });
    compose.append(el('span', 'threads-compose-note', 'Sending is unavailable.'));
  }
  function paint(showPending = false) {
    pending?.destroy(); pending = null;
    rememberScroll(); rememberHistoryPosition(); listBody = null; tabButtons = new Map();
    void composer?.dispose?.(); composer = null; composerHost = null; historyHost = null;
    historyChat?.destroy(); historyChat = null; historyThreadId = null;
    detailMark = null; detailTitle = null; detailSubtitle = null; summaryView?.destroy(); summaryView = null;
    root.replaceChildren();
    if (showPending) {
      root.className = (hostClass + ' threads-view threads-pending').trim();
      pending = mountAllPending(root, { controller: questionController(), mark, browseState,
        onBack: () => select(null), onThread(id, questionId) { pendingQuestion = questionId; select(id, true); },
        verify: summaryActions.verifyPending, sendReview: summaryActions.sendReview });
      pending.update(decisions(), notice);
      return;
    }
    const thread = threads.find(item => item.id === selected);
    root.className = `${hostClass} threads-view ${thread ? 'threads-detail' : switchFrom ? 'threads-switch' : 'threads-list'}${thread && maximized ? ' threads-maximized' : ''}`.trim();
    if (thread) paintThread(thread); else { selected = null; maximized = false; paintList(); }
  }
  return {
    rememberHistoryPosition,
    pendingOrigin: () => pendingQuestion ? { back: openPending, focusQuestion: pendingQuestion } : undefined,
    updatePending(message = notice) {
      notice = message;
      if (pending) pending.update(decisions(), notice);
      else if (listBody) paintList();
    },
    updateSummary(model) { summaryView?.update(model); historyChat?.updateSummary(model.summary, model.hue); historyChat?.setQuestions(questionController?.(), { threadId: selected, questions: model.questions, review: model.review, verify: summaryActions.verifyQuestion }); },
    jumpSource(source, control, valid) { const id = selected; if (valid()) historyChat?.prepare(); return control.jump(() => historyChat?.findSource(source), () => !!id && selected === id && valid()); },
    jumpQuestion(id, control, valid) {
      if (!historyChat?.openQuestion(id)) return false;
      return control.jump(() => historyChat?.findQuestion(id), valid);
    },
    // Direct links and restored sources need not be in the attention list.
    // Start with a blank detail so no cached title or revoked composer carries over.
    openChecked(id) {
      threads = threads.filter(row => row.id !== id);
      threads.push({ id, title: '' });
      select(id);
    },
    open(id) {
      if (threads.some(row => row.id === id)) select(id);
    },
    update(value, { filingOnly = false } = {}) {
      threads = Array.isArray(value) ? value.slice() : [];
      if (pending) { pending.update(decisions(), notice); return; }
      const current = threads.find(item => item.id === selected);
      if (current && historyHost) {
        detailMark?.replaceChildren(...mark(current).childNodes);
        setLaneHue(detailMark, current.hue);
        if (detailTitle) detailTitle.textContent = current.title || '';
        if (current.title) composer?.setPlaceholder?.(`Message ${current.title}`);
        if (detailSubtitle) {
          detailSubtitle.textContent = current.subtitle || current.lane || '';
          detailSubtitle.hidden = !detailSubtitle.textContent;
        }
        if (filingOnly) return;
        summaryView?.setEnabled(!current.historyRevoked);
        summaryView?.update(current);
        showLinks(current);
        if (current.historyRevoked && composerHost) {
          void composer?.dispose?.(); composer = null;
          composerHost.replaceChildren();
          composerHost.hidden = true;
        }
        historyChat?.ledger(current, true, current.historyPosition);
        historyChat?.setQuestions(questionController?.(), { threadId: selected, questions: current.historyRevoked ? [] : current.questions, review: current.historyRevoked ? undefined : current.review, verify: summaryActions.verifyQuestion });
      } else if (!selected && !switchFrom && listBody) paintList();
      else if (!filingOnly) paint();
    },
    destroy() {
      rememberScroll(); rememberHistoryPosition();
      pending?.destroy();
      summaryView?.destroy();
      historyChat?.destroy();
      const cleanup = composer?.dispose?.();
      composerDrafts.clear(); threads = []; selected = null; root.replaceChildren();
      return cleanup;
    },
  };
}
if (typeof module !== 'undefined') module.exports = { mountThreads };
else window.mountThreads = mountThreads;
