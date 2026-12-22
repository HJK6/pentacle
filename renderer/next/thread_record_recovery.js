'use strict';

const { threadRecordPresentation } = require('../../pentacle-chat-core/src/services/threadRecord.ts');

// Local delivery and remote work are independent. Pending pages include
// requests made on other devices and can be older than the visible transcript.
function createThreadRecordRecovery({ host, threadId, records, actions, readable, writable,
  retry, resume, announce, onReply, getShow }) {
  const doc = host.ownerDocument;
  let local = [], revision = 0, reading = false, status = '';
  let pending = new Map(), collecting = new Map(), cursor, lookupOffset = 0;
  const resolved = new Set();

  function render() {
    const labels = new Set();
    host.replaceChildren();
    for (const item of local) {
      const id = item.intent.request_id;
      const presentation = threadRecordPresentation(item.state);
      if (presentation.state === 'sent') {
        labels.add('Sent');
        if (presentation.working) labels.add('Working');
        else resolved.add(id);
        continue;
      }
      const row = doc.createElement('div'); row.className = 'thread-recovery-card'; row.dataset.threadRequestId = id;
      const copy = doc.createElement('div'); copy.className = 'thread-recovery-copy';
      const text = doc.createElement('span'); text.textContent = item.intent.input || 'Image';
      const label = doc.createElement('b');
      label.textContent = { sending: 'Sending', failed: 'Failed', draft: 'Draft' }[presentation.state];
      copy.append(text, label); row.append(copy); host.append(row);
      if (presentation.state === 'draft' && resume) {
        const button = doc.createElement('button'); button.type = 'button'; button.textContent = 'Resume';
        button.onclick = () => resume(item.intent);
        row.append(button);
      }
      if (presentation.retry && writable()) {
        const button = doc.createElement('button'); button.type = 'button'; button.textContent = 'Retry';
        button.addEventListener('click', () => { if (!button.disabled) { button.disabled = true; void retry(item.intent); } });
        row.append(button);
      }
    }
    if (resolved.size) labels.add('Sent');
    for (const id of pending.keys()) {
      if (!resolved.has(id)) { labels.add('Sent'); labels.add('Working'); break; }
    }
    status = [...labels].join(' · '); announce();
  }

  async function reload() {
    const ticket = ++revision;
    const items = await records.list(threadId);
    if (!readable() || ticket !== revision) return;
    local = items; render();
  }
  async function scan() {
    // Continue a long scan on the next refresh. Never infer completion from
    // an interrupted, invalid or partial page sequence.
    for (let i = 0; i < 8; i++) {
      const page = await actions.readPending(threadId, cursor);
      if (!readable()) return;
      for (const row of page.pending) {
        if (collecting.has(row.request_id)) throw new Error('Duplicate pending thread request');
        collecting.set(row.request_id, row.dispatch_id);
      }
      if (page.next_key === null) {
        const matches = local.filter(item => item.state === 'unknown' && collecting.has(item.intent.request_id))
          .map(({ intent }) => [intent.request_id, collecting.get(intent.request_id)]);
        if (matches.length) await records.confirmPending(threadId, matches);
        if (!readable()) return;
        for (const id of pending.keys()) if (!collecting.has(id)) resolved.add(id);
        pending = collecting; collecting = new Map(); cursor = undefined;
        if (matches.length) await reload();
        else render();
        return;
      }
      cursor = page.next_key;
    }
  }
  async function refresh() {
    if (!readable() || reading) return;
    reading = true;
    try {
      await reload();
      if (!readable()) return;
      try { await scan(); } catch (_) { collecting = new Map(); cursor = undefined; }
      const lookups = local.filter(item => item.state === 'unknown'
        || (item.state === 'saved' && pending.get(item.intent.request_id) !== item.dispatchId));
      // Bound each refresh even if the entire local outbox lost its receipts.
      let changed = false;
      for (let i = 0; i < Math.min(8, lookups.length); i++) {
        if (!readable()) return;
        const item = lookups[lookupOffset++ % lookups.length];
        try {
          const next = await actions.lookupRecord(item, writable() ? getShow : undefined);
          if (next.state !== item.state) changed = true;
          if (readable() && next.state === 'answered') onReply(item.intent.request_id);
        } catch (_) { /* An unavailable read never changes delivery. */ }
      }
      if (changed && readable()) await reload();
    } finally { reading = false; }
  }
  return { reload, refresh, status: () => status };
}
module.exports = { createThreadRecordRecovery };
