'use strict';

const { decorateSendLines } = require('./chat_status');

// Join by request, never by text. The ledger owns order, authorship and media
// as soon as a saved row arrives, even if its receipt is still in flight.
function withThreadSends(history, sends) {
  if (!sends.size) return history;
  const remaining = new Map(sends);
  const rows = history.map(entry => {
    if (entry.kind !== 'input' || !remaining.delete(entry.requestId)) return entry;
    return { ...entry, receiptCaption: 'sent' };
  });
  for (const [requestId, turn] of remaining) {
    if (turn.local) rows.push({ ...turn, kind: 'input', requestId, identity: ['outgoing', requestId] });
  }
  return rows;
}

function renderThreadHistory(host, entries, transcriptView) {
  if (typeof transcriptView?.renderTranscriptTimelineHtml !== 'function') throw new Error('Thread history unavailable');
  const identity = entry => JSON.stringify(entry.identity);
  const transcriptItems = entries.map(entry => ({ id: identity(entry), timestamp: entry.happenedAt, timestampLabel: '',
    attachments: entry.attachments, voice: entry.voice,
    sendState: entry.sendState, receiptCaption: entry.receiptCaption, optimisticId: entry.optimisticId,
    label: '', text: entry.text, kind: entry.kind === 'input' ? 'USER' : entry.kind === 'event' ? 'SYSTEM' : 'ASSIST_TEXT',
    tone: entry.kind === 'input' ? 'user' : entry.kind === 'event' ? 'system' : 'assistant', isUser: entry.kind === 'input',
    displayRule: entry.kind === 'input' ? 'bubble:user' : entry.kind === 'event' ? 'activity:thread-event' : 'bubble:assistant',
    eventCase: '', provider: '', source: '', threadAuthor: entry.author, threadSourcePointer: entry.pointer, threadRequestId: entry.requestId }));
  host.innerHTML = transcriptView.renderTranscriptTimelineHtml({ transcriptItems }, undefined,
    { pictureCards: true, allowReplies: false, allowQueuedSendNow: false, allowFailedDiscard: true });
  decorateSendLines(host);
  const metadata = new Map(entries.map(entry => [identity(entry), entry]));
  for (const row of host.querySelectorAll('[data-transcript-key]')) {
    let key;
    try { key = JSON.parse(row.getAttribute('data-transcript-key'))[1]; } catch (_) { continue; }
    const entry = metadata.get(key);
    if (entry?.requestId) row.dataset.threadRequestId = entry.requestId;
    const label = entry?.sourceMissing ? 'Source unavailable' : entry?.preview ? 'Preview' : '';
    if (label) { const note = host.ownerDocument.createElement('div'); note.className = 'threads-entry-label';
      note.textContent = label; row.after(note); }
  }
}
module.exports = { renderThreadHistory, withThreadSends };
