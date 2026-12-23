'use strict';

const { decorateSendLines } = require('./chat_status');
const { compareTranscriptTimes } = require('../../pentacle-chat-core/src/services/transcriptTime.ts');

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
    if (entry.detail === 'opened') {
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
  return visible;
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

const renderedMarkup = new WeakMap();
function chatChildKey(node) {
  if (node.nodeType !== 1) return null;
  if (node.dataset.transcriptKey) return node.dataset.transcriptKey;
  if (node.classList.contains('slot-chat-v3-turn'))
    return 'turn:' + (node.querySelector('[data-transcript-key]')?.dataset.transcriptKey ?? '');
  return null;
}

// Keep the shared renderer's message rows in place between live updates.
// Compare its markup so presentation changes such as Copy feedback and loaded
// photos do not get undone by a repeat poll.
function updateChatChildren(host, next) {
  const currentByKey = new Map([...host.children].map(row => [chatChildKey(row), row]));
  let position = host.firstChild;
  for (const incoming of [...next.childNodes]) {
    const key = chatChildKey(incoming), markup = incoming.outerHTML ?? incoming.nodeValue;
    const matched = key ? currentByKey.get(key)
      : position && !chatChildKey(position) && renderedMarkup.get(position) === markup ? position : null;
    if (key) currentByKey.delete(key);
    const current = matched?.nodeName === incoming.nodeName ? matched : null;
    const row = current ?? incoming;
    if (current && renderedMarkup.get(current) !== markup) {
      if (current.classList.contains('slot-chat-v3-turn')) updateChatChildren(current, incoming);
      else {
        for (const name of current.getAttributeNames()) if (!incoming.hasAttribute(name)) current.removeAttribute(name);
        for (const { name, value } of incoming.attributes) current.setAttribute(name, value);
        current.replaceChildren(...incoming.childNodes);
      }
    }
    renderedMarkup.set(row, markup);
    if (row !== position) host.insertBefore(row, position);
    position = row.nextSibling;
  }
  while (position) {
    const nextRow = position.nextSibling;
    position.remove();
    position = nextRow;
  }
}

function renderThreadHistory(host, entries, transcriptView, { chat = false } = {}) {
  if (typeof transcriptView?.renderTranscriptTimelineHtml !== 'function') throw new Error('Thread history unavailable');
  const identity = chat ? threadChatEntryKey : entry => JSON.stringify(entry.identity);
  const transcriptItems = entries.map(entry => ({ id: identity(entry), timestamp: entry.happenedAt, timestampLabel: '',
    attachments: entry.attachments, voice: entry.voice, dashboardLink: entry.dashboardLink,
    sendState: entry.sendState, receiptCaption: entry.receiptCaption, optimisticId: entry.optimisticId,
    label: '', text: entry.text, kind: entry.kind === 'input' ? 'USER' : entry.kind === 'event' ? 'SYSTEM' : 'ASSIST_TEXT',
    tone: entry.kind === 'input' ? 'user' : entry.kind === 'event' ? 'system' : 'assistant', isUser: entry.kind === 'input',
    displayRule: entry.kind === 'input' ? 'bubble:user' : entry.kind === 'event' ? 'activity:thread-event' : 'bubble:assistant',
    eventCase: '', provider: '', source: '', threadAuthor: entry.author, threadSourcePointer: entry.pointer, threadRequestId: entry.requestId }));
  const template = chat ? host.ownerDocument.createElement('template') : null;
  const target = template?.content ?? host;
  (template ?? host).innerHTML = transcriptView.renderTranscriptTimelineHtml({ transcriptItems }, undefined,
    { showDashboardLinks: true, pictureCards: true, allowReplies: false, allowQueuedSendNow: false, allowFailedDiscard: true });
  decorateSendLines(target);
  const metadata = new Map(entries.map(entry => [identity(entry), entry]));
  for (const row of target.querySelectorAll('[data-transcript-key]')) {
    let key;
    try { key = JSON.parse(row.getAttribute('data-transcript-key'))[1]; } catch (_) { continue; }
    const entry = metadata.get(key);
    if (entry?.requestId) row.dataset.threadRequestId = entry.requestId;
    const label = entry?.sourceMissing ? 'Source unavailable' : entry?.preview ? 'Preview' : '';
    if (label) { const note = host.ownerDocument.createElement('div'); note.className = 'threads-entry-label';
      note.textContent = label; row.after(note); }
  }
  if (template) updateChatChildren(host, target);
}
module.exports = { renderThreadHistory, threadChatEntries, threadChatEntryKey, withThreadSends };
