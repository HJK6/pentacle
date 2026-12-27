'use strict';

const { mountThreadDecision } = require('./thread_review_view');
const { mountComposer } = require('./composer');
const { mountLedgerComposer } = require('./chat_delivery');
const { compareTranscriptTimes } = require('../../pentacle-chat-core/src/services/transcriptTime.ts');
const { resolveMessageSummary } = require('../../pentacle-chat-core/src/services/messageSummary.ts');

// Project registry facts in the Chat face only. Keep the ledger identities and
// raw source rows for paging and audit, including rows with no visible bubble.
function threadChatEntries(history) {
  const staffed = new Set(), visible = [];
  for (const entry of history) {
    if (entry.kind !== 'event' || entry.subjectKind !== 'thread_event') {
      visible.push(entry);
      continue;
    }
    const source = entry.pointer?.thread_id;
    if (entry.detail === 'renamed') {
      // A missing source never shows the title it was saved with.
      const title = entry.sourceMissing ? '' : (entry.text || '').trim();
      visible.push({ ...entry, text: title ? `Renamed to ${title}` : 'Thread renamed' });
    } else if (entry.detail === 'opened') {
      if (entry.sourceMissing) visible.push({ ...entry, text: 'Thread opened' });
    } else if (entry.detail === 'lead_set') {
      // The frozen registry event carries a prior binding in its own formatted
      // preview. This also identifies a replacement when its earlier page is
      // still unloaded. Use it only to label this typed event.
      const replacement = staffed.has(source) || /^\S+ @ \S+ replaces /.test(entry.text);
      staffed.add(source);
      if (replacement || entry.sourceMissing)
        visible.push({ ...entry, text: replacement ? 'Thread lead changed' : 'Thread lead updated' });
    } else if (entry.detail === 'lead_cleared') {
      staffed.add(source);
      visible.push({ ...entry, text: 'Thread lead removed' });
    } else visible.push(entry);
  }
  return visible.filter(meaningfulChatEntry);
}

function meaningfulChatEntry(entry) {
  return entry.kind !== 'event' || entry.sourceMissing || (/[\p{L}\p{N}]/u.test(entry.text || '') && !/^activity$/i.test((entry.text || '').trim()));
}

function threadMarkSvg(doc, path) {
  if (!path) return null;
  const svg = doc.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 16 16'); svg.setAttribute('width', '16'); svg.setAttribute('height', '16');
  const shape = doc.createElementNS('http://www.w3.org/2000/svg', 'path');
  shape.setAttribute('d', path); shape.setAttribute('fill', 'none'); shape.setAttribute('stroke', 'currentColor');
  shape.setAttribute('stroke-width', '1.8'); shape.setAttribute('stroke-linecap', 'round'); shape.setAttribute('stroke-linejoin', 'round');
  svg.append(shape); return svg;
}

function threadChatEntryKey(entry) {
  return JSON.stringify(entry.chatIdentity ?? entry.identity);
}

// Join by request, never by text. The ledger owns order, authorship and media
// as soon as a saved row arrives, even if its receipt is still in flight.
function withThreadSends(history, sends, latestAccepted = 0) {
  if (!sends.size) return history;
  const remaining = new Map(sends);
  const counts = new Map();
  for (const entry of history) {
    if (entry.kind === 'input' && sends.has(entry.requestId))
      counts.set(entry.requestId, (counts.get(entry.requestId) ?? 0) + 1);
  }
  const rows = history.map(entry => {
    if (entry.kind !== 'input' || counts.get(entry.requestId) !== 1) return entry;
    const turn = remaining.get(entry.requestId);
    remaining.delete(entry.requestId);
    return { ...entry, receiptCaption: 'sent', ...(turn.local && {
      chatIdentity: ['outgoing', entry.requestId], arrived: false,
    }) };
  });
  const confirmed = [];
  for (const [requestId, turn] of remaining) {
    if (!turn.local) continue;
    const entry = { ...turn, kind: 'input', requestId, identity: ['outgoing', requestId] };
    if (turn.receiptCaption === 'sent' || turn.sendState === 'sent') {
      // The receipt proves that a subsequent latest page covers the saved
      // input. Until that page arrives, keep one untimed row at the tail.
      if (latestAccepted <= (turn.confirmedAfter ?? 0)) confirmed.push({ ...entry, happenedAt: undefined });
    } else rows.push(entry);
  }
  // Ledger order and provisional local times use the shared Chat comparison.
  if (rows.length > history.length) rows.sort((a, b) => compareTranscriptTimes(Date.parse(a.happenedAt), Date.parse(b.happenedAt)));
  return rows.concat(confirmed);
}

const { decorateSendLines, decorateAgentRows } = require('./chat_status');
const { linkAssistantNames } = require('./lane_links');
const { promiseMarkers, withPromiseReceipts } = require('./promise_markers');
const { FIRST_ROWS, PAGE_ROWS, PENTACLE_PER_STREAM_MAX_EVENTS, newTailRows, rowsFrom } = require('./chat_history');
const { ledgerSourceId, ledgerJumpId, nativeSourceId, renderedSourceRow, paintSourceLines, repaintKeepingLines } = require('./thread_sources');

// Chat views resolve the same bundled renderer from their document. No
// conversation adapter supplies a renderer or alternate DOM representation.
function sharedView(host) {
  const env = host.ownerDocument.defaultView;
  const renderer = env?.PentacleChatView;
  if (!renderer) throw new Error('Shared Chat view unavailable');
  return renderer;
}

function ledgerDetail(entries, summaries) {
  return { transcriptItems: entries.map(entry => ({
    // A summary needs his full words behind it, so a preview or missing source shows none.
    summary: entry.kind === 'input' && !entry.preview && !entry.sourceMissing
      ? resolveMessageSummary(summaries, entry.subjectStream, [entry.subjectId], entry.summary) : undefined,
    id: threadChatEntryKey(entry),
    timestamp: entry.happenedAt, timestampLabel: '',
    attachments: entry.attachments, voice: entry.voice, dashboardLink: entry.dashboardLink,
    sendState: entry.sendState, receiptCaption: entry.delivery === 'not_delivered' ? 'not-delivered' : entry.receiptCaption, optimisticId: entry.optimisticId,
    label: '', text: entry.text, kind: entry.kind === 'input' ? 'USER' : entry.kind === 'event' ? 'SYSTEM' : 'ASSIST_TEXT',
    tone: entry.kind === 'input' ? 'user' : entry.kind === 'event' ? 'system' : 'assistant', isUser: entry.kind === 'input',
    displayRule: entry.kind === 'input' ? 'bubble:user' : entry.kind === 'event' ? 'activity:thread-event' : 'bubble:assistant',
    eventCase: '', provider: '', source: '', threadRequestId: entry.requestId,
    threadSourceMissing: entry.sourceMissing, threadPreview: entry.preview,
  })) };
}

// These rows belong to the registered view only. Keep them out of the
// stream store, its paging counts, native source lookup and send controls.
function withHomeExchanges(detail, entries) {
  if (!entries?.length) return detail;
  const native = detail?.transcriptItems || [];
  const receipts = new Set(native.filter(item => String(item.id).startsWith('thread-receipt:')).map(item => item.messageId));
  const bySource = new Map();
  for (const row of entries) {
    if (row.kind === 'reply' && receipts.has('publication:' + row.subjectId)) continue;
    bySource.set(threadChatEntryKey(row), row);
  }
  const rows = [...bySource.values()];
  const linked = ledgerDetail(rows).transcriptItems.map((item, index) => ({
    ...item, threadAuthor: rows[index].author, threadRequestId: undefined,
  }));
  const byTime = (a, b) => compareTranscriptTimes(Date.parse(a.timestamp), Date.parse(b.timestamp));
  linked.sort((a, b) => byTime(a, b) || (a.id < b.id ? -1 : a.id > b.id ? 1 : 0));
  const transcriptItems = [];
  let index = 0;
  for (const item of native) {
    while (index < linked.length && byTime(linked[index], item) < 0) transcriptItems.push(linked[index++]);
    transcriptItems.push(item);
  }
  return { ...detail, transcriptItems: transcriptItems.concat(linked.slice(index)) };
}

function markExchanges(element, stream, entries) {
  if (!entries?.length) return;
  const sources = new Map(entries.map(row => [JSON.stringify([stream, threadChatEntryKey(row)]), row]));
  for (const row of element.querySelectorAll('[data-transcript-key]')) {
    const entry = sources.get(row.dataset.transcriptKey);
    if (!entry) continue;
    row.dataset.homeExchange = entry.author;
    row.setAttribute('aria-description', entry.author);
    row.title = [entry.author, entry.happenedAt].filter(Boolean).join(' · ');
  }
}

const panes = new WeakMap();
function paneFor(element) {
  let pane = panes.get(element);
  if (!pane) {
    pane = { rows: FIRST_ROWS, top: null, tail: null, anchor: null, loading: false, pinned: true, deferred: false, touched: 0, opened: true, waiting: false, lastTop: 0, heldTop: null, tailText: null, summary: null };
    panes.set(element, pane);
  }
  return pane;
}
function selecting(element) {
  const selection = element.ownerDocument.getSelection?.();
  return !!selection && !selection.isCollapsed && (element.contains(selection.anchorNode) || element.contains(selection.focusNode));
}
const atLatest = scroller => scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < 80;
function moveTo(scroller, pane, top) { scroller.scrollTop = top; pane.lastTop = scroller.scrollTop; }

function transcriptRows(element) {
  return [...element.querySelectorAll('[data-transcript-key]')].filter(row => {
    const rect = row.getBoundingClientRect();
    return rect.width > 0 && rect.height > 0 && !row.parentElement.closest('[data-transcript-key]');
  });
}
function transcriptPlace(element, nativeOnly = false) {
  if (paneFor(element).pinned) return null;
  const scroller = element.parentElement, top = scroller.scrollTop;
  const viewport = scroller.getBoundingClientRect();
  if (!scroller.clientHeight || !viewport.width || !viewport.height) return { top };
  const rows = [...element.querySelectorAll('[data-transcript-key]')].filter(row => !nativeOnly || !row.hasAttribute('data-home-exchange'))
    .map(row => ({ row, rect: row.getBoundingClientRect() }))
    .filter(({ rect }) => rect.width > 0 && rect.height > 0);
  const visible = rows.find(({ rect }) => rect.top >= viewport.top && rect.top < viewport.bottom)
    || rows.find(({ rect }) => rect.top < viewport.top && rect.bottom > viewport.top);
  return visible ? { top, key: visible.row.dataset.transcriptKey, offset: visible.rect.top - viewport.top } : { top };
}
function restoreTranscriptPlace(element, place) {
  const scroller = element.parentElement, viewport = scroller.getBoundingClientRect();
  if (place.key && scroller.clientHeight && viewport.width > 0 && viewport.height > 0) {
    const row = [...element.querySelectorAll('[data-transcript-key]')].find(item => item.dataset.transcriptKey === place.key);
    const rect = row?.getBoundingClientRect();
    if (rect && rect.width > 0 && rect.height > 0) return scroller.scrollTop + rect.top - viewport.top - place.offset;
  }
  return place.top;
}

// Both Status source links and exact question cards reveal the same mounted
// row. Check authority again after layout and after scrolling.
async function revealChatRow(body, findRow, current) {
  const env = body.ownerDocument.defaultView;
  const frame = () => new Promise(resolve => env?.requestAnimationFrame ? env.requestAnimationFrame(resolve) : setTimeout(resolve, 0));
  await frame();
  if (!current()) return null;
  findRow()?.scrollIntoView?.({ block: 'center', inline: 'nearest' });
  await frame();
  if (!current()) return null;
  const row = findRow(), viewport = body.getBoundingClientRect(), bounds = row?.getBoundingClientRect();
  return bounds && bounds.height > 0 && viewport.height > 0 && bounds.bottom > viewport.top && bounds.top < viewport.bottom ? row : null;
}

// Lines from a status change must not move the reader.
function holdingPlace(scroller, host, change) {
  const top = scroller.getBoundingClientRect().top, height = scroller.scrollHeight;
  const pinned = height - scroller.clientHeight - scroller.scrollTop <= 2;
  const anchor = [...host.querySelectorAll('[data-transcript-key]')].find(row => row.getBoundingClientRect().bottom > top);
  const before = anchor?.getBoundingClientRect().top;
  change();
  if (!scroller.clientHeight) return;
  const pane = paneFor(host), end = () => Math.max(0, scroller.scrollHeight - scroller.clientHeight);
  pane.heldTop = null;
  // A line can move from above the reader to below, so an unchanged height still needs checking, at the end too.
  if (pinned) scroller.scrollTop = end();
  else if (anchor) {
    scroller.scrollTop += anchor.getBoundingClientRect().top - before;
    // Still above the end: nothing moves this reader until they scroll or the chat itself changes.
    if (end() - scroller.scrollTop > 2) pane.heldTop = scroller.scrollTop;
  }
}
// The page's catalog boards (renderer/next/hosted_dashboards.js entries) a typed link to
// a catalog board may draw as a card. Thread histories repaint when they change; the
// page repaints its transcripts.
let dashboardBoards = [];
const ledgerChats = new Set();
function setDashboardBoards(boards) {
  const next = (boards || []).map(({ id, name, kind }) => ({ id, name, kind }));
  if (JSON.stringify(next) === JSON.stringify(dashboardBoards)) return false;
  dashboardBoards = next;
  for (const repaint of ledgerChats) repaint();
  return true;
}

const chatMounts = new WeakMap();
function mountChat(host, conversation = {}) {
  if (chatMounts.has(host)) throw new Error('Chat is already mounted in this pane');
  let current = conversation, pending = null, paintedHistory = [], paintedSummary = null, paintedHue = null, pendingPosition = null, restoredPosition = false;
  let activeEditor = null, scroll = null, destroyed = false, questionHost = null, questionUnmount = null, questionContext = null, questionController = null, questionKey = null;
  let paintedThread = null, unwatch = null, paintedSummaries;
  const doc = host.ownerDocument, scroller = host.parentElement;
  const view = () => sharedView(host);
  const messageSummaries = () => doc.defaultView?.PentacleChatStore?.getState?.().messageSummaries;
  // A pushed message summary redraws a saved thread without waiting for its next read.
  function watchSummaries() {
    unwatch ??= doc.defaultView?.PentacleChatStore?.subscribe?.(() => {
      // A read still waiting to draw is newer than what is painted.
      if (paintedThread && messageSummaries() !== paintedSummaries) paintLedger(pending || { ...paintedThread, summary: paintedSummary }, true);
    });
  }
  function markup({ source, extras = {} } = current) {
    return (source.note || '') + (view().renderTranscriptTimelineHtml(source.detail, undefined, {
      showDashboardLinks: true, dashboardBoards, pictureCards: true, ...extras.renderOptions,
    }) || source.empty || '');
  }
  function replace(html) {
    repaintKeepingLines(host, () => view().replaceTranscriptHtml(host, html));
  }
  function ledgerRow(source) { return renderedSourceRow(host, '', ledgerSourceId(paintedHistory, source)); }
  function ledgerWords(source) {
    const key = ledgerSourceId(paintedHistory, source);
    const entry = key && paintedHistory.find(row => threadChatEntryKey(row) === key);
    return entry && !entry.preview ? entry.text : null;
  }
  const paintFacts = () => paintSourceLines(host, paintedSummary, ledgerRow, ledgerWords, paintedHue);
  function ledgerNote(thread) {
    const error = thread.historyError ? '<div class="next-history-note threads-entry-label" role="status">History unavailable.</div>' : '';
    const label = thread.retryHistory ? 'Retry thread history' : 'Show earlier messages';
    const older = '<button type="button" class="next-history-earlier threads-older" data-chat-control-key="older"'
      + (!thread.hasOlder && !thread.retryHistory ? ' hidden' : '') + (thread.loadingOlder ? ' disabled' : '') + '>' + label + '</button>';
    return older + error;
  }
  let ledgerThread = null;
  const repaintLedger = () => {
    // A pane whose page or element is gone without destroy() leaves the registry.
    if (!host.isConnected || !host.ownerDocument.defaultView) { ledgerChats.delete(repaintLedger); return; }
    if (ledgerThread) paintLedger(ledgerThread, true);
  };
  function paintLedger(thread, preservePlace, reveal = false) {
    if (destroyed) return;
    ledgerThread = thread;
    ledgerChats.add(repaintLedger);
    if (!thread.historyRevoked && (!reveal && scroller.hidden || selecting(host))) {
      // Selection can defer additions, never the withdrawal of a row or its controls.
      const retained = new Set((thread.history || []).map(row => JSON.stringify(row.identity)));
      if (paintedHistory.every(row => row.local || retained.has(JSON.stringify(row.identity)))) {
        pending = thread; return;
      }
    }
    pending = null;
    const savedPosition = thread.historyRevoked ? null : pendingPosition;
    pendingPosition = null;
    const previousTop = scroller.scrollTop, previousHeight = scroller.scrollHeight;
    const history = thread.historyRevoked ? [] : withThreadSends(threadChatEntries(thread.history || []), thread.sends || new Map(), thread.latestAccepted);
    const oldKeys = paintedHistory.map(threadChatEntryKey), oldIds = paintedHistory.map(row => JSON.stringify(row.identity));
    const newIds = history.map(row => JSON.stringify(row.identity));
    // With nothing new said, a status change or a held place keeps a reader who is above the end.
    // An older page lands before the first row shown, so it is not something new said.
    const existing = new Set(oldIds), from = newIds.findIndex(row => existing.has(row));
    const keep = from >= 0 && newIds.slice(from).every(row => existing.has(row)) && history.at(-1)?.text === paintedHistory.at(-1)?.text
      && previousHeight - scroller.clientHeight - previousTop > 2
      && (paneFor(host).heldTop === previousTop || (thread.summary ?? null) !== (paintedSummary ?? null));
    const pinned = !keep && (scroll?.atLatest() ?? previousHeight - scroller.clientHeight - previousTop <= 2);
    const viewportTop = scroller.getBoundingClientRect().top;
    const anchor = [...host.querySelectorAll('[data-transcript-key]')].find(row => row.getBoundingClientRect().bottom > viewportTop);
    const anchorKey = anchor?.getAttribute('data-transcript-key'), anchorTop = anchor?.getBoundingClientRect().top;
    const anchorIndex = anchorKey ? oldKeys.findIndex(key => JSON.stringify(['', key]) === anchorKey) : -1;
    const anchorEntry = anchorIndex >= 0 ? history[newIds.indexOf(oldIds[anchorIndex])] : null;
    paintedThread = thread; paintedSummaries = messageSummaries(); watchSummaries();
    const detail = ledgerDetail(history, paintedSummaries);
    replace(markup({ source: { detail, note: ledgerNote(thread) }, extras: { renderOptions: { allowReplies: false, allowQueuedSendNow: false, allowFailedDiscard: true } } }));
    decorateSendLines(host);
    paintedHistory = history;
    paintedSummary = thread.summary;
    paintedHue = thread.hue ?? paintedHue;
    paintFacts();
    current.actions?.historyRendered?.(host, history);
    current.extras?.paintMedia?.(host, history);
    if (savedPosition) {
      restoredPosition = true;
      scroller.scrollTop = savedPosition.pinned ? Math.max(0, scroller.scrollHeight - scroller.clientHeight)
        : restoreTranscriptPlace(host, savedPosition);
    } else if (preservePlace) {
      const retainedKey = anchorEntry ? JSON.stringify(['', threadChatEntryKey(anchorEntry)]) : anchorKey;
      const replacement = retainedKey && [...host.querySelectorAll('[data-transcript-key]')].find(row => row.getAttribute('data-transcript-key') === retainedKey);
      if (pinned) scroller.scrollTop = Math.max(0, scroller.scrollHeight - scroller.clientHeight);
      else if (replacement) scroller.scrollTop += replacement.getBoundingClientRect().top - anchorTop;
      else {
        const first = oldIds.length ? newIds.indexOf(oldIds[0]) : -1;
        const last = oldIds.length ? newIds.indexOf(oldIds.at(-1)) : -1;
        scroller.scrollTop = previousTop + (first > 0 && last === newIds.length - 1 ? scroller.scrollHeight - previousHeight : 0);
      }
    }
    paneFor(host).heldTop = keep && scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop > 2 ? scroller.scrollTop : null;
    if (scroll) {
      const shown = new Set(oldKeys);
      const added = pinned ? 0 : history.filter((entry, index) => entry.arrived && !entry.sourceMissing
        && (entry.kind === 'input' || entry.kind === 'reply') && !existing.has(newIds[index])
        && !shown.has(threadChatEntryKey(entry))).length;
      scroll.sync(savedPosition?.pinned ?? pinned, savedPosition ? 0 : added, thread.historyRevoked);
    }
  }
  const resume = () => { if (pending && !scroller.hidden && !selecting(host)) paintLedger(pending, true); };
  const click = event => {
    const button = event.target.closest?.('.threads-older');
    if (!button || !current.actions?.older) return;
    current.actions.older();
  };
  doc.addEventListener('selectionchange', resume);
  host.addEventListener('click', click);
  function clearQuestions() {
    questionUnmount?.();
    questionHost?.remove();
    questionUnmount = questionHost = questionContext = questionController = questionKey = null;
  }
  function setQuestions(controller, context) {
    if (!controller || (!context?.questions?.length && !context?.review) || typeof context.verify !== 'function') {
      clearQuestions();
      return;
    }
    const key = JSON.stringify([context.threadId, context.questions, context.review]);
    if (questionController === controller && questionKey === key && questionContext?.verify === context.verify) return;
    if (questionController === controller && questionContext?.threadId === context.threadId && !context.review && questionUnmount?.update) {
      Object.assign(questionContext, context); questionKey = key;
      questionUnmount.update(questionContext); return;
    }
    const pinned = context.review && scroller && atLatest(scroller) && !selecting(host);
    clearQuestions();
    questionController = controller; questionContext = { ...context, level: 'thread' }; questionKey = key;
    questionContext.threadScope = { active: true, context: questionContext };
    questionHost = doc.createElement('div');
    questionHost.className = 'chat-inline-questions';
    host.after(questionHost);
    questionUnmount = mountThreadDecision(questionHost, controller, questionContext);
    if (pinned) moveTo(scroller, paneFor(host), scroller.scrollHeight);
  }
  function findQuestion(id) {
    return [...(questionHost?.querySelectorAll('[data-question-id].next-question-card') || [])]
      .find(row => row.dataset.questionId === id) || null;
  }
  function openQuestion(id) {
    return !!questionController?.selectContextQuestion(questionContext, id) && !!findQuestion(id);
  }
  // The pane owns one message box. A late or second mount is refused before it draws.
  function compose(options) {
    if (destroyed || activeEditor) throw new Error('Chat composer unavailable');
    const editor = activeEditor = mountComposer(options), dispose = editor.dispose;
    let closing;
    editor.dispose = () => {
      if (!closing) { if (activeEditor === editor) activeEditor = null; closing = dispose(); }
      return closing;
    };
    return editor;
  }
  const api = {
    markup(next) { current = next; return markup(); },
    replace,
    compose,
    composeLedger: (host, options) => mountLedgerComposer(host, { ...options, compose }),
    clear(message = '') {
      pending = null; paintedHistory = []; paintedSummary = null; paintedHue = null; paintedThread = null; clearQuestions();
      host.textContent = message;
    },
    setScroll(control) { scroll = control; },
    ledger(thread, preservePlace = true, position = null) {
      if (position && !restoredPosition) pendingPosition = position;
      paintLedger(thread, preservePlace);
    },
    position() {
      const top = scroller.getBoundingClientRect().top;
      const anchor = [...host.querySelectorAll('[data-transcript-key]')].find(row => row.getBoundingClientRect().bottom > top);
      return { top: scroller.scrollTop, pinned: paneFor(host).heldTop !== scroller.scrollTop
          && (scroll?.atLatest() ?? (scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2)),
        key: anchor?.getAttribute('data-transcript-key'), offset: anchor && anchor.getBoundingClientRect().top - top };
    },
    resume,
    prepare() { if (pending && !selecting(host)) paintLedger(pending, false, true); },
    updateSummary(summary, hue = paintedHue) {
      paintedSummary = summary; paintedHue = hue;
      holdingPlace(scroller, host, paintFacts);
    },
    findSource: source => renderedSourceRow(host, '', ledgerJumpId(paintedHistory, source)),
    setQuestions, clearQuestions, findQuestion, openQuestion,
    destroy() {
      if (destroyed) return;
      destroyed = true; pending = null; paintedHistory = []; paintedSummary = null; paintedThread = null; clearQuestions();
      unwatch?.();
      ledgerChats.delete(repaintLedger); ledgerThread = null;
      doc.removeEventListener('selectionchange', resume); host.removeEventListener('click', click);
      void activeEditor?.dispose(); scroll?.dispose(); chatMounts.delete(host);
    },
  };
  chatMounts.set(host, api);
  return api;
}
function chatFor(host) { return chatMounts.get(host) || mountChat(host); }
// An addressed editor in Home uses the same local delivery rows, without
// opening or copying the destination's conversation into Home.
function renderLedgerDelivery(host, history, sends, latestAccepted) {
  const entries = withThreadSends(history, sends, latestAccepted).filter(row => row.local === true);
  const renderer = sharedView(host);
  renderer.replaceTranscriptHtml(host, renderer.renderTranscriptTimelineHtml(ledgerDetail(entries), undefined, {
    showDashboardLinks: true, dashboardBoards, pictureCards: true, allowReplies: false, allowQueuedSendNow: false, allowFailedDiscard: true,
  }));
  decorateSendLines(host);
  host.hidden = entries.length === 0;
}
function renderLedgerHistory(host, entries, { exactSource = false } = {}) {
  const chat = chatFor(host);
  const summaries = host.ownerDocument.defaultView?.PentacleChatStore?.getState?.().messageSummaries;
  chat.replace(chat.markup({ source: { detail: ledgerDetail(exactSource ? entries : entries.filter(meaningfulChatEntry), summaries) },
    extras: { renderOptions: { allowReplies: false, allowQueuedSendNow: false, allowFailedDiscard: true } } }));
  decorateSendLines(host);
}

// The ordinary history source supplies the store window and paging transport.
// The Chat surface owns rendering, selection, viewport and counted navigation.
function createChatWindow({ source, actions, extras, env }) {
  const { store, historyReads } = source;
  const nativeSourceItems = new WeakMap();
  function nativeRow(host, stream, item) {
    return renderedSourceRow(host, stream, nativeSourceId(nativeSourceItems.get(host) || [], stream, item));
  }
  async function revealNativeRow(host, stream, resolveId, current) {
    const pane = paneFor(host);
    pane.fillDone = true; pane.pinned = false; pane.touched = Date.now();
    while (current()) {
      const detail = store.selectSessionDetail(stream, { visibleCount: 'all', includeDraft: false });
      const id = resolveId(detail?.transcriptItems || []);
      if (id != null) {
        let row = renderedSourceRow(host, stream, id);
        if (!row) {
          pane.rows = Math.max(pane.rows, detail.transcriptItems.length);
          pane.expanded = true; pane.holding = false;
          paintRows(host, stream, true);
          row = renderedSourceRow(host, stream, id);
        }
        return current() ? row : null;
      }
      if (!historyReads.hasOlder(stream)) break;
      const before = historyReads.retained(stream).oldest;
      const page = await historyReads.loadOlderPage(stream, current);
      if (!current() || !page?.ok || !page.received || historyReads.retained(stream).oldest === before) break;
    }
    return null;
  }
  async function revealNativeSource(host, stream, source, control, current) {
    if (!await revealNativeRow(host, stream, items => nativeSourceId(items, stream, source), current)) return false;
    return control.jump(() => nativeRow(host, stream, source), current);
  }
  function revealNativeOccurrence(host, stream, messageId, daemonSeq, current) {
    return revealNativeRow(host, stream, items => {
      const matches = items.filter(item => item.isUser && item.messageId === messageId && item.daemonSeq === daemonSeq);
      return matches.length === 1 ? matches[0].id : null;
    }, current);
  }
  function revealNativeMessage(host, stream, messageId, current) {
    return revealNativeRow(host, stream, items => {
      const matches = items.filter(item => item.messageId === messageId);
      return matches.length === 1 ? matches[0].id : null;
    }, current);
  }
  function nativeWords(host, stream, source) {
    const items = nativeSourceItems.get(host) || [];
    const id = nativeSourceId(items, stream, source);
    return id == null ? null : items.find(item => item.id === id)?.text;
  }
  function paintNativeFacts(host, stream, summary, hue) {
    paintSourceLines(host, summary, source => nativeRow(host, stream, source), source => nativeWords(host, stream, source), hue);
  }
  function updateNativeSummary(host, stream, summary, hue) {
    holdingPlace(host.parentElement, host, () => paintNativeFacts(host, stream, summary, hue));
  }
  function node(tag, cls, parent) {
    const el = env.document.createElement(tag); el.className = cls; parent?.append(el); return el;
  }
  function button(label, icon, cls) {
    const el = node('button', cls); el.type = 'button'; el.title = label;
    el.setAttribute('aria-label', label); el.innerHTML = icon; return el;
  }
  // The line above the messages: why there are none yet, or the way to earlier ones.
  function historyNote(id, detail, status, thread) {
    if (status.message) return `<div class="next-history-note" role="status">${status.message}${status.retry
      ? '<button type="button" class="next-history-retry">Retry</button>' : ''}</div>`;
    if (!(detail?.remainingCount > 0) && !historyReads.hasOlder(id) && !thread?.hasOlder) {
      return thread?.retryHistory && !thread.loadingOlder
        ? '<button type="button" class="next-history-earlier">Retry thread history</button>' : '';
    }
    return historyReads.loadingOlder(id) || thread?.loadingOlder ? '<div class="next-history-note" role="status">Loading earlier messages…</div>'
      : '<button type="button" class="next-history-earlier">Show earlier messages</button>';
  }
  // Measure real rows, not the thread's synthetic minimum height or its status line.
  function normalBoundary(element) {
    const rows = transcriptRows(element), scroller = element.parentElement;
    if (!rows.length || !scroller.clientHeight) return null;
    const bottom = rows.at(-1).getBoundingClientRect().bottom;
    const padding = scroller.scrollHeight - (bottom - scroller.getBoundingClientRect().top + scroller.scrollTop);
    const leading = rows[0].getBoundingClientRect().top - scroller.getBoundingClientRect().top + scroller.scrollTop;
    const limit = bottom + Math.max(0, padding) + Math.max(0, leading) - 8 * scroller.clientHeight;
    return rows.find(row => row.getBoundingClientRect().top >= limit) || rows.at(-1);
  }
  function rowCountFor(element, id, key, max) {
    let rowId;
    try { rowId = JSON.parse(key)[1]; } catch { return max; }
    const contains = count => store.selectSessionDetail(id, { visibleCount: count, includeDraft: false })
      ?.transcriptItems?.some(item => item.id === rowId);
    if (!contains(max)) return max; // Indivisible groups and synthetic rows stay whole.
    let low = 1, high = max;
    while (low < high) {
      const mid = Math.floor((low + high) / 2);
      if (contains(mid)) high = mid; else low = mid + 1;
    }
    return low;
  }
  // `place` is a saved scroll offset to return to: always for a chat just opened
  // here, and for one coming back into view only if its reader had moved up.
  // It is taken (true) once the stage has its final widths, since text reflows
  // with them, and once the chat's messages are there to return to.
  // Where a reader further up the chat is; null for one following the latest message.
  function updateBottom(element) {
    const pane = paneFor(element), scroller = element.parentElement, control = pane.bottom;
    if (!control) return;
    control.hidden = !scroller.clientHeight || scroller.scrollHeight <= scroller.clientHeight || atLatest(scroller);
    control.style.top = `${scroller.offsetTop + scroller.clientHeight - 40}px`;
  }
  function scheduleFill(element, id) {
    const pane = paneFor(element), scroller = element.parentElement;
    if (pane.fillDone || pane.fillPending || !id || !historyReads.canFill(id)) return;
    if (pane.fillAwait) {
      const retained = historyReads.retained(id);
      if (!(retained.oldest < pane.fillAwait.oldest)) {
        if (retained.count >= PENTACLE_PER_STREAM_MAX_EVENTS) pane.fillDone = true;
        return;
      }
      pane.fillAwait = null;
    }
    const generation = pane.generation;
    pane.fillPending = true;
    env.requestAnimationFrame(async () => {
      if (pane.generation !== generation) return;
      pane.fillPending = false;
      if (element.dataset.streamId !== id || pane.fillDone || !scroller.clientHeight) return;
      const rows = transcriptRows(element);
      if (rows.length && rows.at(-1).getBoundingClientRect().bottom - rows[0].getBoundingClientRect().top >= scroller.clientHeight) {
        pane.fillDone = true; return;
      }
      const detail = store.selectSessionDetail(id, { visibleCount: pane.rows, includeDraft: false });
      if (detail?.remainingCount > 0) {
        pane.rows += Math.min(PAGE_ROWS, detail.remainingCount);
        paintTranscript(element, id); return;
      }
      if (!historyReads.hasOlder(id)) { pane.fillDone = true; return; }
      const retained = historyReads.retained(id);
      pane.fillPending = true;
      const result = await historyReads.loadOlderPage(id, () => pane.generation === generation && element.dataset.streamId === id && !pane.fillDone);
      if (pane.generation !== generation || element.dataset.streamId !== id) return;
      pane.fillPending = false;
      const repeated = pane.lastFill?.before === result?.before && pane.lastFill?.next === result?.next;
      pane.lastFill = result && { before: result.before, next: result.next };
      if (!result?.ok || !result.received || result.before === result.next || repeated) { pane.fillDone = true; return; }
      pane.fillAwait = { oldest: retained.oldest };
      const waiting = pane.fillAwait;
      env.setTimeout(() => {
        if (pane.generation === generation && pane.fillAwait === waiting) { pane.fillDone = true; pane.fillAwait = null; }
      }, 5000);
      paintTranscript(element, id);
      scheduleFill(element, id);
    });
  }
  function paintTranscript(element, id, place = null) {
    const pane = paneFor(element), scroller = element.parentElement;
    paintRows(element, id);
    if (!id || source.layingOut() || pane.waiting) return false;
    const opened = pane.opened;
    pane.opened = false;
    if (place === null) return false;
    if (opened || !pane.pinned) {
      moveTo(scroller, pane, restoreTranscriptPlace(element, place));
      pane.pinned = atLatest(scroller);
    } else moveTo(scroller, pane, scroller.scrollHeight);
    return true;
  }
  const homeMarkers = promiseMarkers(actions.cc, env);
  const boundMarkers = promiseMarkers(actions.cc, env);
  function paintRows(element, id, reveal = false, flushOrigins = false) {
    const context = source.context(element, id);
    if (!reveal && context.hidden) return;
    const pane = paneFor(element);
    if (element.dataset.streamId !== (id || '')) {
      nativeSourceItems.delete(element);
      delete element.dataset.rendered;
      Object.assign(pane, { rows: FIRST_ROWS, top: null, tail: null, anchor: null, loading: false, older: null, pinned: true, deferred: false, touched: 0, opened: true, waiting: false, lastTop: 0, heldTop: null, tailText: null, summary: null, fillDone: false, fillPending: false, fillAwait: null, lastFill: null, generation: {}, expanded: false, holding: false });
    }
    element.dataset.streamId = id || '';
    // A held viewport or text selection must never restore withdrawn words.
    if (pane.exchangeVersion !== context.thread?.exchangeVersion) {
      pane.exchangeVersion = context.thread?.exchangeVersion;
      flushOrigins = true;
    }
    if (!id) {
      if (context.home) homeMarkers.clear();
      chatFor(element).clear('Loading chat…');
      return;
    }
    // Repainting would drop a selection the reader is still making.
    if (!flushOrigins && element.dataset.rendered !== undefined && selecting(element)) { pane.deferred = true; return; }
    pane.deferred = false;
    const scroller = element.parentElement;
    // A pane out of view has no height to measure, so it keeps what its reader last chose.
    // A live frame can paint after native scrolling moves the viewport but before
    // its scroll event arrives. Respect that upward move before choosing to stick.
    if (element.dataset.rendered !== undefined && pane.pinned && scroller.clientHeight > 0 && scroller.getBoundingClientRect().width > 0
        && scroller.scrollTop < pane.lastTop && !atLatest(scroller)) pane.pinned = false;
    const summaryChanged = (context.thread?.summary ?? null) !== pane.summary;
    if (element.dataset.rendered !== undefined && scroller.clientHeight) {
      const latest = store.selectSessionDetail(id, { visibleCount: 1, includeDraft: false })?.transcriptItems?.at(-1);
      const settled = latest?.id === pane.tail && latest?.text === pane.tailText;
      const marked = pane.heldTop === scroller.scrollTop;
      if (settled && (marked || summaryChanged)) pane.pinned = scroller.scrollHeight - scroller.clientHeight - scroller.scrollTop <= 2;
      else if (!settled && marked) { pane.pinned = atLatest(scroller); pane.heldTop = null; }
    }
    const stick = !element.dataset.rendered || pane.pinned;
    if (!flushOrigins && pane.holding && !stick) return;
    if (pane.holding && !flushOrigins) { pane.holding = false; pane.rows = FIRST_ROWS; }
    const oldHtml = element.dataset.rendered, oldRows = pane.rows, oldTop = pane.top, oldTail = pane.tail;
    const place = !stick && oldHtml !== undefined ? transcriptPlace(element) : null;
    const select = () => store.selectSessionDetail(id, { visibleCount: pane.rows, includeDraft: false });
    let detail = select();
    // Further up the chat, new messages extend the window instead of sliding it. After a
    // dropped connection they can also come in above the newest row, so its top row stays.
    const all = stick ? null : store.selectSessionDetail(id, { visibleCount: 'all', includeDraft: false })?.transcriptItems;
    const wanted = stick ? 0 : Math.max(pane.rows + newTailRows(all, pane.tail), rowsFrom(all, pane.top));
    if (wanted > pane.rows) { pane.rows = wanted; detail = select(); }
    pane.top = detail?.transcriptItems?.[0]?.id ?? null;
    pane.tail = detail?.transcriptItems?.at(-1)?.id ?? null;
    pane.tailText = detail?.transcriptItems?.at(-1)?.text;
    pane.summary = context.thread?.summary ?? null;
    const bound = context.thread;
    if (bound) {
      const first = detail?.transcriptItems?.find(item => !String(item.id).startsWith('fallback:') && Number.isFinite(Date.parse(item.timestamp)));
      if (first && bound.coverNative && !bound.loadingOlder) {
        const generation = pane.generation;
        queueMicrotask(() => {
          if (pane.generation === generation && source.context(element, id).thread?.coverNative === bound.coverNative)
            bound.coverNative(Date.parse(first.timestamp));
        });
      }
      detail = withPromiseReceipts(detail, bound.id, bound.receipts);
      nativeSourceItems.set(element, detail?.transcriptItems || []);
    } else { nativeSourceItems.delete(element); chatFor(element).clearQuestions(); }
    // Always painted, so a line cannot outlive the thread binding that drew it.
    const paintThreadMarkers = () => paintNativeFacts(element, id, bound?.summary, bound?.hue);
    const markers = context.home ? homeMarkers : bound ? boundMarkers : null;
    if (markers) {
      const publications = (detail?.transcriptItems || []).filter(item => item.messageId?.startsWith('publication:'));
      markers.show(element, bound ? 'thread' : 'home', bound ? bound.id : id, publications.map(item => [item.id, item.messageId.slice(12)]));
    }
    detail = withHomeExchanges(detail, bound?.exchanges);
    const chat = chatFor(element);
    const transcript = chat.markup({ source: { detail }, extras: { renderOptions: { streamId: id, threadId: bound?.id, secretViewQuestions: extras.secretViewQuestions?.() || [], allowQueuedSendNow: true, allowFailedDiscard: true, ...(context.home && { assistantThreadLabels: extras.assistantLabels?.() }) } } });
    const status = historyReads.status(id);
    pane.waiting = !!status.message;
    const note = historyNote(id, detail, status, bound);
    const html = note + (transcript || (note ? '' : '<div class="empty">No messages yet.</div>'));
    const targets = context.home ? extras.laneTargets() : [];
    const linkVersion = JSON.stringify(targets);
    if (element.dataset.rendered === html && element.dataset.linkVersion === linkVersion) {
      if (flushOrigins) markExchanges(element, id, bound?.exchanges);
      decorateSendLines(element, store);
      // The card renders before updateNativeSummary, so measure before the first change to the lines.
      if (summaryChanged) holdingPlace(scroller, element, paintThreadMarkers);
      else paintThreadMarkers();
      pane.anchor = null;
      updateBottom(element);
      scheduleFill(element, id);
      return;
    }
    // Open agent and tool rows stay open across a repaint.
    chat.replace(html);
    markExchanges(element, id, bound?.exchanges);
    decorateSendLines(element, store);
    decorateAgentRows(element);
    element.dataset.rendered = html;
    element.dataset.linkVersion = linkVersion;
    markers?.paint();
    paintThreadMarkers();
    if (context.home) {
      linkAssistantNames(element, targets);
      for (const update of element.querySelectorAll('.slot-chat-lane-update[data-lane-id]')) {
        update.tabIndex = 0;
        update.setAttribute('role', 'button');
      }
    }
    extras.paintMedia(element);
    // Origin changes must repaint the held reading window without restoring
    // its old HTML, which may contain an unauthorized label or quote.
    if (!flushOrigins && !pane.expanded && scroller.clientHeight && scroller.scrollHeight > 8 * scroller.clientHeight + 2) {
      const boundary = normalBoundary(element);
      const visible = place?.key && [...element.querySelectorAll('[data-transcript-key]')].find(row => row.dataset.transcriptKey === place.key);
      const first = boundary && transcriptRows(element)[0];
      const removed = first && boundary ? boundary.getBoundingClientRect().top - first.getBoundingClientRect().top : 0;
      if (place?.key && (!visible || (boundary && (visible.getBoundingClientRect().top < boundary.getBoundingClientRect().top
          || restoreTranscriptPlace(element, place) - removed < 0)))) {
        // Preserve the reader if trimming removes the row or makes its offset unreachable.
        chat.replace(oldHtml);
        markExchanges(element, id, bound?.exchanges);
        element.dataset.rendered = oldHtml; pane.rows = oldRows; pane.top = oldTop; pane.tail = oldTail; pane.holding = true;
        decorateSendLines(element, store); decorateAgentRows(element); paintThreadMarkers();
        if (context.home) linkAssistantNames(element, targets);
        extras.paintMedia(element);
        moveTo(scroller, pane, restoreTranscriptPlace(element, place));
        updateBottom(element);
        return;
      }
      const count = boundary && rowCountFor(element, id, boundary.dataset.transcriptKey, pane.rows);
      if (count && count < pane.rows) {
        pane.rows = count; pane.top = null;
        paintRows(element, id);
        if (place && !stick) moveTo(scroller, pane, restoreTranscriptPlace(element, place));
        return;
      }
    }
    if (pane.anchor) {
      // Earlier messages were added above; keep the reader's place.
      const top = pane.anchor.key ? restoreTranscriptPlace(element, pane.anchor)
        : pane.anchor.top + scroller.scrollHeight - pane.anchor.height;
      moveTo(scroller, pane, Math.max(0, top));
      pane.anchor = null;
    } else if (stick) moveTo(scroller, pane, scroller.scrollHeight);
    else if (flushOrigins && place) moveTo(scroller, pane, restoreTranscriptPlace(element, place));
    pane.pinned = pane.expanded ? atLatest(scroller) : stick;
    updateBottom(element);
    scheduleFill(element, id);
  }
  async function showEarlier(element) {
    const pane = paneFor(element), id = element.dataset.streamId, scroller = element.parentElement;
    if (!id || pane.loading) return;
    pane.fillDone = true;
    if (pane.holding) {
      const all = store.selectSessionDetail(id, { visibleCount: 'all', includeDraft: false });
      pane.rows = Math.max(pane.rows + newTailRows(all?.transcriptItems, pane.tail), rowsFrom(all?.transcriptItems, pane.top));
      pane.holding = false;
    }
    const remaining = () => store.selectSessionDetail(id, { visibleCount: pane.rows, includeDraft: false })?.remainingCount || 0;
    if (!remaining()) {
      if (!historyReads.hasOlder(id)) {
        const thread = source.context(element, id).thread;
        if ((thread?.hasOlder || thread?.retryHistory) && !thread.loadingOlder) await thread.onOlder();
        return;
      }
      // A chat switch resets the pane; a request from before it must not touch the pane after it.
      const request = pane.older = {};
      pane.loading = true;
      try { await historyReads.loadOlder(id, () => remaining() > 0, () => element.dataset.streamId === id); }
      catch (error) { console.warn('[next] earlier messages failed:', error?.message || error); }
      finally { if (pane.older === request) pane.loading = false; }
      if (pane.older !== request || element.dataset.streamId !== id) return;
      pane.older = null;
    }
    const more = remaining();
    if (more && !selecting(element)) {
      pane.anchor = { ...(transcriptPlace(element) || { top: scroller.scrollTop }), height: scroller.scrollHeight };
      pane.rows += Math.min(PAGE_ROWS, more);
      pane.expanded = true;
    }
    paintTranscript(element, id);
  }
  function attachTranscriptScroll(transcript, resetWindow, { counted = false } = {}) {
    const scroller = transcript.parentElement;
    const pane = paneFor(transcript);
    const bottom = pane.bottom = button('Scroll to bottom', '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 4v15m-6-6 6 6 6-6"/></svg>', 'next-scroll-bottom');
    bottom.hidden = true;
    scroller.parentElement.insertBefore(bottom, scroller.nextSibling);
    const count = counted ? node('span', 'next-scroll-bottom-count', bottom) : null;
    let unread = 0;
    if (count) { count.hidden = true; count.setAttribute('aria-hidden', 'true'); }
    function syncBottom() {
      updateBottom(transcript);
      if (!count) return;
      if (scroller.clientHeight && atLatest(scroller)) unread = 0;
      count.hidden = unread === 0;
      count.textContent = unread || '';
      bottom.setAttribute('aria-label', unread ? 'Scroll to bottom, ' + unread + ' unread' : 'Scroll to bottom');
    }
    bottom.addEventListener('click', () => {
      pane.fillDone = true; pane.expanded = false; pane.holding = false; pane.rows = FIRST_ROWS; pane.pinned = true;
      resetWindow?.();
      moveTo(scroller, pane, scroller.scrollHeight); unread = 0; syncBottom();
    });
    for (const type of ['wheel', 'touchstart']) scroller.addEventListener(type, () => { pane.fillDone = true; }, { passive: true });
    scroller.addEventListener('keydown', event => {
      if (['ArrowUp', 'ArrowDown', 'PageUp', 'PageDown', 'Home', 'End', ' '].includes(event.key)) pane.fillDone = true;
    });
    scroller.addEventListener('scroll', () => {
      // Only the reader moving up lets go of the latest message; a pane that grows or narrows does not.
      if (!scroller.clientHeight) return;
      const top = scroller.scrollTop, up = top < pane.lastTop, down = top > pane.lastTop;
      pane.lastTop = top;
      if (top !== pane.heldTop) pane.heldTop = null;
      if (up || down) pane.fillDone = true;
      if (atLatest(scroller)) {
        pane.pinned = true;
        if (pane.holding) { pane.holding = false; pane.rows = FIRST_ROWS; pane.top = null; paintTranscript(transcript, transcript.dataset.streamId); }
      } else if (up) pane.pinned = false;
      if (down && pane.expanded) {
        const boundary = normalBoundary(transcript), viewport = scroller.getBoundingClientRect();
        if (boundary && viewport.top >= boundary.getBoundingClientRect().top) {
          const place = transcriptPlace(transcript);
          pane.expanded = false; pane.rows = rowCountFor(transcript, transcript.dataset.streamId, boundary.dataset.transcriptKey, pane.rows); pane.top = null;
          paintTranscript(transcript, transcript.dataset.streamId, place);
        }
      }
      syncBottom();
    }, { passive: true });
    // Late pictures, a new width or a returning card change the height; a reader at the latest message stays there.
    // A row the reader just opened is theirs to read, so that growth does not move them.
    const observer = env.ResizeObserver && new env.ResizeObserver(() => {
      syncBottom();
      if (!pane.fillDone && !pane.fillPending) scheduleFill(transcript, transcript.dataset.streamId);
      if (!pane.pinned || pane.anchor || !scroller.clientHeight || scroller.scrollTop === pane.heldTop) return;
      if (Date.now() - pane.touched < 500) pane.pinned = atLatest(scroller);
      else moveTo(scroller, pane, scroller.scrollHeight);
    });
    observer?.observe(transcript);
    observer?.observe(scroller);
    transcript.addEventListener('click', event => {
      if (event.target.closest('summary, [data-summary-flip]')) pane.touched = Date.now();
    });
    return {
      atLatest: () => scroller.clientHeight ? atLatest(scroller) : pane.pinned,
      sync(pinned, added, reset) {
        pane.pinned = pinned;
        pane.lastTop = scroller.scrollTop;
        unread = reset ? 0 : unread + added;
        syncBottom();
      },
      dispose() { observer?.disconnect(); bottom.remove(); },
    };
  }

  return { paintTranscript, paintRows, showEarlier, attachTranscriptScroll, revealNativeSource, revealNativeOccurrence, revealNativeMessage, updateNativeSummary, clearBoundMarkers() { boundMarkers.clear(); }, clearMarkers() { homeMarkers.clear(); boundMarkers.clear(); } };
}

module.exports = { createChatWindow, mountChat, chatFor, renderLedgerHistory, renderLedgerDelivery, setDashboardBoards, revealChatRow, withThreadSends, threadChatEntryKey, threadMarkSvg,
  paneFor, selecting, atLatest, moveTo, transcriptRows, transcriptPlace, restoreTranscriptPlace };
