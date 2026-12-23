'use strict';

function ledgerSourceId(entries, source) {
  const { threadChatEntryKey } = require('./chat');
  const matches = entries.filter(row => row.happenedAt === source.happened_at && row.subjectKind === source.subject_kind
    && row.subjectStream === source.subject_stream && row.subjectId === source.subject_id && !row.sourceMissing);
  if (matches.length !== 1) return null;
  const key = threadChatEntryKey(matches[0]);
  return entries.filter(row => threadChatEntryKey(row) === key).length === 1 ? key : null;
}
function nativeSourceId(items, stream, source) {
  if (source.subject_stream !== stream) return null;
  const matches = items.filter(item => {
    if (source.subject_kind === 'direct_message') return item.isUser && item.threadSourceRequestId === source.subject_id;
    if (source.subject_kind === 'operator_message') return item.isUser && Number.isSafeInteger(item.daemonSeq) && item.messageId === source.subject_id;
    if (source.subject_kind === 'publication') return !item.isUser && item.kind === 'ASSIST_TEXT' && item.messageId === `publication:${source.subject_id}`;
    if (source.subject_kind === 'direct_reply') return !item.isUser && item.kind === 'ASSIST_TEXT' && Number.isSafeInteger(item.daemonSeq)
      && String(item.daemonSeq) === source.subject_id;
    return false;
  });
  return matches.length === 1 ? matches[0].id : null;
}
function renderedSourceRow(host, stream, id) {
  if (id == null) return null;
  const key = JSON.stringify([stream, id]);
  const matches = [...(host.querySelectorAll?.('[data-transcript-key]') || [])].filter(row => row.getAttribute('data-transcript-key') === key);
  return matches.length === 1 ? matches[0] : null;
}
function sourceRecords(summary) {
  const current = summary?.current;
  const rows = [current?.objective, ...(current?.checks || []), ...(current?.decisions || []), ...(summary?.events || []), ...(summary?.decisions || [])];
  return [...new Map(rows.filter(row => row?.source && row.kind !== 'progress').map(row => [row.sequence, row])).values()];
}
function paintSourceMarkers(host, summary, findRow) {
  const groups = new Map();
  for (const record of sourceRecords(summary)) {
    const row = findRow(record.source);
    if (!row) continue;
    const facts = groups.get(row) || [];
    facts.push(record); groups.set(row, facts);
  }
  for (const old of host.querySelectorAll?.('.thread-source-marker') || []) {
    const facts = groups.get(old.parentElement);
    if (!facts || old.dataset.sequences !== facts.map(record => record.sequence).join(',')) old.remove();
    else groups.delete(old.parentElement);
  }
  const doc = host.ownerDocument;
  for (const [row, facts] of groups) {
    const marker = doc.createElement('details'); marker.className = 'thread-source-marker';
    marker.dataset.sequences = facts.map(record => record.sequence).join(',');
    const heading = doc.createElement('summary');
    heading.textContent = facts.map(record => ({ objective: 'Objective recorded', check: record.state === 'met' ? 'Check met' : 'Check recorded', decision: 'Decision saved' })[record.kind]).join(' · ');
    marker.append(heading);
    for (const record of facts) {
      const line = doc.createElement('div'); line.textContent = record.choice ?? record.text; marker.append(line);
      if (record.reason) { const reason = doc.createElement('div'); reason.textContent = record.reason; marker.append(reason); }
    }
    row.append(marker);
  }
}
module.exports = { ledgerSourceId, nativeSourceId, renderedSourceRow, paintSourceMarkers };
