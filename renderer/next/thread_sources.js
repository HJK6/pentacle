'use strict';
const { setLaneHue } = require('./thread_filing');
const { threadFactLabel } = require('../../pentacle-chat-core/src/services/threadFactLabels.ts');
const { objectiveMark, scopeMark } = require('./objective_mark');
const { paintFilingCards } = require('./thread_filing_cards');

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
// One pass over the rendered rows, for a caller that looks up many. A key on two rows names neither.
function renderedSourceRows(host) {
  const rows = new Map();
  for (const row of host.querySelectorAll?.('[data-transcript-key]') || []) {
    const key = row.getAttribute('data-transcript-key');
    rows.set(key, rows.has(key) ? null : row);
  }
  return (stream, id) => id == null ? null : rows.get(JSON.stringify([stream, id])) || null;
}
function renderedSourceRow(host, stream, id) { return renderedSourceRows(host)(stream, id); }
// The facts the client already holds. A replaced decision stays replaced in every held copy.
function sourceRecords(summary) {
  const current = summary?.current;
  const rows = [current?.objective, current?.scope, ...(current?.checks || []), ...(current?.decisions || []), ...(summary?.events || []), ...(summary?.decisions || [])];
  const held = new Map();
  for (const row of rows) {
    if (!row?.source || row.kind === 'progress') continue;
    held.set(row.sequence, held.get(row.sequence)?.active === false ? { ...row, active: false } : row);
  }
  return [...held.values()];
}
function groupByRow(records, findRow) {
  const groups = new Map();
  for (const record of records) {
    const row = findRow(record.source);
    if (!row) continue;
    const facts = groups.get(row) || [];
    facts.push(record); groups.set(row, facts);
  }
  return groups;
}
// A line inside a collapsed group would not be seen, so it follows the group.
function outermostRow(host, row) {
  for (let node = row?.parentElement; node && node !== host; node = node.parentElement) if (node.hasAttribute('data-transcript-key')) row = node;
  return row;
}
function paintCheckMarkers(host, records, findRow) {
  const groups = groupByRow(records, findRow);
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
    heading.textContent = facts.map(record => record.state === 'met' ? 'Check met' : 'Check recorded').join(' · ');
    marker.append(heading);
    for (const record of facts) {
      const line = doc.createElement('div'); line.textContent = record.text; marker.append(line);
      if (record.reason) { const reason = doc.createElement('div'); reason.textContent = record.reason; marker.append(reason); }
    }
    row.append(marker);
  }
}

// An objective takes its target mark and a scope its ring; a decision's dot is drawn by the stylesheet.
function eventMark(doc, kind) {
  const mark = doc.createElement('span'); mark.className = 'thread-event-mark'; mark.setAttribute('aria-hidden', 'true');
  if (kind === 'objective') mark.append(objectiveMark(doc));
  if (kind === 'scope') mark.append(scopeMark(doc));
  return mark;
}
function eventLine(doc, record, words) {
  const node = (tag, cls, text) => {
    const element = doc.createElement(tag); element.className = cls;
    if (text != null) element.textContent = text;
    return element;
  };
  const superseded = record.kind === 'decision' && record.active === false;
  const line = node(words ? 'details' : 'div', `thread-event-line is-${record.kind}${superseded ? ' superseded' : ''}`);
  const head = node(words ? 'summary' : 'div', 'thread-event-head');
  const copy = node('span', 'thread-event-copy');
  copy.append(node('small', '', threadFactLabel(record)), node('b', '', record.kind === 'decision' ? record.choice : record.text));
  head.append(eventMark(doc, record.kind), copy,
    node('span', 'thread-event-number', record.kind === 'decision' ? `P${record.sequence}` : ''));
  line.append(head);
  if (words) line.append(node('div', 'thread-event-words', words));
  return line;
}
const linePainted = new WeakMap();
function paintEventLines(host, records, findRow, sourceWords, hue) {
  const doc = host.ownerDocument;
  const identity = (after, sequence) => JSON.stringify([after, sequence]);
  const old = new Map([...host.querySelectorAll?.('.thread-event-line') || []].map(line => [identity(line.dataset.after, line.dataset.sequence), line]));
  for (const [row, facts] of groupByRow(records, findRow)) {
    let previous = row;
    for (const record of facts) {
      const words = sourceWords(record.source) || '';
      const painted = JSON.stringify([threadFactLabel(record), record.choice ?? record.text, words]);
      const sequence = String(record.sequence), after = row.getAttribute('data-transcript-key');
      const key = identity(after, sequence);
      let line = old.get(key);
      old.delete(key);
      if (!line || linePainted.get(line) !== painted) {
        const next = eventLine(doc, record, words);
        if (line?.open && words) next.open = true;
        line?.remove();
        line = next;
        linePainted.set(line, painted);
        line.dataset.sequence = sequence;
      }
      line.dataset.after = after;
      if (hue) setLaneHue(line, hue);
      if (previous.nextSibling !== line) previous.after(line);
      previous = line;
    }
  }
  for (const line of old.values()) line.remove();
}

// Objectives and decisions read as lines after their source message; checks keep their marker on it.
// `timeline` names the loaded messages, so that filing cards can be placed among them by time.
function paintSourceMarkers(host, summary, findRow, sourceWords = () => null, hue = null, timeline = null) {
  const records = sourceRecords(summary);
  paintCheckMarkers(host, records.filter(record => record.kind === 'check'), findRow);
  const lines = records.filter(record => threadFactLabel(record)).sort((a, b) => a.sequence - b.sequence);
  paintEventLines(host, lines, source => outermostRow(host, findRow(source)), sourceWords, hue);
  // Without cards only the old ones are removed, so the loaded messages are not walked.
  const loaded = summary?.filings?.length ? timeline?.() : null;
  paintFilingCards(host, summary?.filings || [], (loaded?.rows || []).map(({ at, row }) => ({ at, row: outermostRow(host, row) })),
    !!loaded?.exhausted);
}

// Lines are not part of the rendered transcript, so it is repainted without them
// and no message row has to move around one.
function repaintKeepingLines(host, repaint) {
  // A card holds no open state, so it is dropped here and painted again.
  for (const card of [...host.querySelectorAll?.('.thread-filing-card') || []]) card.remove();
  const lines = [...host.querySelectorAll?.('.thread-event-line') || []];
  for (const line of lines) line.remove();
  repaint();
  if (!lines.length) return;
  const last = new Map([...host.querySelectorAll('[data-transcript-key]')].map(row => [row.getAttribute('data-transcript-key'), row]));
  for (const line of lines) {
    const previous = last.get(line.dataset.after);
    if (!previous) continue;
    previous.after(line);
    last.set(line.dataset.after, line);
  }
}
module.exports = { ledgerSourceId, nativeSourceId, renderedSourceRow, renderedSourceRows, paintSourceMarkers, repaintKeepingLines };
