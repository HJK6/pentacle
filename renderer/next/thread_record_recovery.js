'use strict';

const { threadRecordPresentation } = require('../../pentacle-chat-core/src/services/threadRecord.ts');

// Local delivery and remote work are independent. Pending pages include
// requests made on other devices and can be older than the visible transcript.
function createThreadRecordRecovery({ host, threadId, records, actions, readable, writable,
  retry, resume, onSends, onWorking, onReply, getShow, confirmationReads = new Map(), latestRead = () => 0 }) {
  const doc = host.ownerDocument;
  let local = [], revision = 0, reading = false;
  let pending = new Map(), collecting = new Map(), cursor, lookupOffset = 0;
  const resolved = new Set();

  const visible = new Set();
  function render() {
    const sends = new Map();
    host.replaceChildren();
    const working = new Set();
    for (const { intent, state, destinationThreadId, happenedAt } of local) {
      const id = intent.request_id;
      const presentation = threadRecordPresentation(state);
      if (presentation.state === 'draft') {
        const row = doc.createElement('div'); row.className = 'thread-recovery-card';
        row.textContent = 'Draft · ' + (intent.input || 'Image');
        const button = doc.createElement('button'); button.type = 'button'; button.textContent = 'Resume';
        button.onclick = () => resume(intent);
        row.append(button); host.append(row);
        continue;
      }
      if (presentation.working) working.add(id);
      else if (presentation.state === 'sent') resolved.add(id);
      if (destinationThreadId && destinationThreadId !== threadId) continue;
      // A cold confirmed record uses the initial read fence (zero). It
      // stays projected until a successful newest read or its exact echo.
      if (presentation.state !== 'sent') visible.add(id);
      else if (visible.has(id) && !confirmationReads.has(id)) confirmationReads.set(id, latestRead());
      sends.set(id, { local: true, happenedAt, confirmedAfter: confirmationReads.get(id), text: intent.input, attachments: intent.attachments, voice: intent.voice,
        ...(presentation.state === 'sent' ? { receiptCaption: 'sent' } : { sendState: presentation.state }),
        ...(presentation.retry && writable() && { optimisticId: id }) });
    }
    for (const id of pending.keys()) {
      if (!resolved.has(id)) working.add(id);
      if (!sends.has(id)) sends.set(id, { receiptCaption: 'sent' });
    }
    onWorking(working.values().next().value);
    onSends(sends);
  }
  async function act(id, discard) {
    const item = local.find(row => row.intent.request_id === id);
    if (!item || !writable() || !threadRecordPresentation(item.state).retry) return;
    if (!discard) return retry(item.intent);
    await records.discard(threadId, id);
    if (readable()) await reload();
  }
  function track(id) { visible.add(id); }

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
        collecting.set(row.request_id, { dispatchId: row.dispatch_id, receiptRead: page.receiptRead });
      }
      if (page.next_key === null) {
        const matches = local.filter(item => item.state === 'unknown' && collecting.has(item.intent.request_id))
          .map(({ intent }) => [intent.request_id, collecting.get(intent.request_id).dispatchId]);
        if (matches.length) {
          await records.confirmPending(threadId, matches);
          for (const [id] of matches) if (!confirmationReads.has(id)) confirmationReads.set(id, collecting.get(id).receiptRead);
        }
        if (!readable()) return;
        for (const id of pending.keys()) if (!collecting.has(id)) resolved.add(id);
        pending = new Map([...collecting].map(([id, item]) => [id, item.dispatchId])); collecting = new Map(); cursor = undefined;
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
  return { reload, refresh, act, track };
}
module.exports = { createThreadRecordRecovery };
