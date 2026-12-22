'use strict';

// Only decorate a visible publication. No local clock, text matching or persistent cache.
function promiseMarkers(cc, env) {
  let selected, timer;
  function paint() {
    if (!selected) return;
    const { node, rows, overdue } = selected;
    for (const row of node.querySelectorAll('[data-transcript-key]')) {
      const key = rows.get(JSON.parse(row.dataset.transcriptKey)[1]);
      const marker = row.querySelector('[data-check-in]');
      if (!overdue.has(key)) marker?.remove();
      else if (!marker) {
        const badge = node.ownerDocument.createElement('strong');
        badge.dataset.checkIn = 'overdue';
        badge.setAttribute('role', 'status');
        badge.textContent = 'Overdue';
        row.prepend(badge);
      }
    }
  }
  function clear() {
    env.clearTimeout(timer);
    if (selected) { selected.overdue.clear(); paint(); }
    selected = null;
  }
  async function refresh(view) {
    if (selected !== view) return;
    let next = 30000;
    try {
      const scope = await cc.threadScopeGet();
      if (selected !== view || !scope || scope.connectionGeneration !== view.epoch) throw new Error();
      if (!scope.namespace) throw new Error();
      if (view.namespace !== scope.namespace) view.overdue.clear();
      view.namespace = scope.namespace;
      paint();
      const reply = await cc.promiseCheckins(scope.namespace, view.kind, view.id);
      if (selected !== view) return;
      const active = cc.webConnectionState?.();
      if (!active?.open || String(active.epoch) !== view.epoch) throw new Error();
      if (reply?.type !== 'assistant.owed.checkins.ok' || !Array.isArray(reply.checkins)) throw new Error();
      const now = Date.parse(reply.as_of);
      view.overdue.clear();
      next = Infinity;
      for (const p of reply.checkins) {
        if (p.overdue === true) view.overdue.add(p.publication_key);
        next = Math.min(next, 30000);
        const remaining = Date.parse(p.due_at) - now;
        if (!p.overdue && remaining > 0) next = Math.min(next, remaining + 10);
      }
    } catch (error) {
      const connection = cc.webConnectionState?.();
      if (error?.code !== 'thread_read_timeout' || !connection?.open
          || String(connection.epoch) !== view.epoch) view.overdue.clear();
    }
    if (selected !== view) return;
    paint();
    if (Number.isFinite(next)) timer = env.setTimeout(() => refresh(view), next);
  }
  function show(node, kind, id, pairs) {
    if (!cc?.promiseCheckins) return;
    const connection = cc.webConnectionState?.();
    if (!connection?.open || !id || !pairs.length) { clear(); return; }
    const epoch = String(connection.epoch);
    const signature = JSON.stringify([kind, id, epoch, pairs]);
    if (selected?.signature === signature) { selected.node = node; paint(); return; }
    // History growth supersedes a read, but the authenticated conversation
    // still owns its last authoritative set. Paint only the current rows.
    const previous = selected?.kind === kind && selected.id === id && selected.epoch === epoch ? selected : null;
    const overdue = new Set(previous?.overdue);
    if (previous && previous.node === node) env.clearTimeout(timer);
    else clear();
    selected = { node, kind, id, rows: new Map(pairs), epoch, signature, namespace: previous?.namespace, overdue };
    paint();
    void refresh(selected);
  }
  function showHistory(node, kind, id, entries) {
    if (!node.querySelector('[data-transcript-key]')) { clear(); return; }
    const publications = entries.filter(e => e.subjectKind === 'publication' && !e.sourceMissing
      && (kind !== 'home' || e.subjectStream === id));
    show(node, kind, id, publications.map(e => [JSON.stringify(e.identity), e.subjectId]));
  }
  return { show, showHistory, clear, paint };
}
// The authorized thread may contain successor receipts absent from the
// original agent stream. Never add them to its stored or standalone Chat.
function withPromiseReceipts(detail, thread, receipts) {
  if (!detail || !Array.isArray(receipts) || !receipts.length) return detail;
  const items = [...(detail.transcriptItems || [])];
  const seen = new Set(items.map(item => item.messageId));
  for (const row of receipts) {
    const messageId = 'publication:' + row?.publication_key;
    if (row?.thread_id !== thread || !row.publication_key || !row.text || seen.has(messageId)) continue;
    seen.add(messageId);
    const receipt = { id:'thread-receipt:' + row.publication_key, messageId, timestamp:row.timestamp,
      timestampLabel:'', label:'', text:row.text, kind:'ASSIST_TEXT', isUser:false, threadAuthor:row.author,
      tone:'assistant', displayRule:'bubble:assistant', eventCase:'assistant-message', provider:'', source:'' };
    const index = items.findIndex(item => Date.parse(item.timestamp) > Date.parse(row.timestamp));
    items.splice(index < 0 ? items.length : index, 0, receipt);
  }
  return { ...detail, transcriptItems:items };
}
module.exports = { promiseMarkers, withPromiseReceipts };
