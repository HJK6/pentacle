'use strict';

function renderThreadHistory(host, entries, transcriptView) {
  if (typeof transcriptView?.renderTranscriptTimelineHtml !== 'function') throw new Error('Thread history unavailable');
  const identity = entry => JSON.stringify(entry.identity);
  const transcriptItems = entries.map(entry => ({ id: identity(entry), timestamp: entry.happenedAt, timestampLabel: '',
    attachments: entry.attachments, voice: entry.voice,
    label: entry.author || '', text: entry.text, kind: entry.kind === 'input' ? 'USER' : entry.kind === 'event' ? 'SYSTEM' : 'ASSIST_TEXT',
    tone: entry.kind === 'input' ? 'user' : entry.kind === 'event' ? 'system' : 'assistant', isUser: entry.kind === 'input',
    displayRule: entry.kind === 'input' ? 'bubble:user' : entry.kind === 'event' ? 'activity:thread-event' : 'bubble:assistant',
    eventCase: '', provider: '', source: '', threadAuthor: entry.author, threadSourcePointer: entry.pointer, threadRequestId: entry.requestId }));
  host.innerHTML = transcriptView.renderTranscriptTimelineHtml({ transcriptItems }, undefined,
    { pictureCards: true, allowReplies: false, allowQueuedSendNow: false, allowFailedDiscard: false });
  const metadata = new Map(entries.map(entry => [identity(entry), entry]));
  const requests = new Map();
  for (const entry of entries) {
    if (entry.kind !== 'input' || !entry.requestId || !entry.text || entry.sourceMissing) continue;
    if (requests.has(entry.requestId)) requests.set(entry.requestId, null);
    else requests.set(entry.requestId, entry.text);
  }
  let previous, lastAuthor;
  for (const row of host.querySelectorAll('[data-transcript-key]')) {
    let key;
    try { key = JSON.parse(row.getAttribute('data-transcript-key'))[1]; } catch (_) { continue; }
    const entry = metadata.get(key);
    if (entry?.author && entry.author !== 'operator' && entry.author !== lastAuthor) {
      lastAuthor = entry.author;
      const author = host.ownerDocument.createElement('div'); author.className = 'threads-entry-label';
      author.textContent = entry.author === 'unknown' ? 'Author unavailable' : entry.author; row.before(author);
    }
    const label = entry?.sourceMissing ? 'Source unavailable' : entry?.preview ? 'Preview' : '';
    if (label) { const note = host.ownerDocument.createElement('div'); note.className = 'threads-entry-label';
      note.textContent = label; row.after(note); }
    const input = entry?.kind === 'reply' && entry.requestId ? requests.get(entry.requestId) : null;
    if (input) { const pair = host.ownerDocument.createElement('div'); pair.className = 'threads-entry-label thread-reply-context';
      pair.textContent = `Reply to: ${input}`;
      // The preceding bubble already supplies this context in an ordinary exchange.
      pair.hidden = previous?.kind === 'input' && previous.requestId === entry.requestId;
      row.after(pair); }
    previous = entry;
  }
}
module.exports = { renderThreadHistory };
