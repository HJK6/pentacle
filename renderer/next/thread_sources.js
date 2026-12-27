'use strict';
const { setLaneHue } = require('./thread_filing');
const { threadFactLabel } = require('../../pentacle-chat-core/src/services/threadFactLabels.ts');
const { objectiveMark } = require('./objective_mark');

function ledgerSourceId(entries, source) {
  const { threadChatEntryKey } = require('./chat');
  const matches = entries.filter(row => row.happenedAt === source.happened_at && row.subjectKind === source.subject_kind
    && row.subjectStream === source.subject_stream && row.subjectId === source.subject_id && !row.sourceMissing);
  if (matches.length !== 1) return null;
  const key = threadChatEntryKey(matches[0]);
  return entries.filter(row => threadChatEntryKey(row) === key).length === 1 ? key : null;
}
// Status jumps only to a direct row that is full now. A compact one still carries its fact line.
function ledgerJumpId(entries, source) {
  const { threadChatEntryKey } = require('./chat');
  const key = ledgerSourceId(entries, source);
  const direct = source.subject_kind === 'direct_message' || source.subject_kind === 'direct_reply';
  return key && direct && entries.find(row => threadChatEntryKey(row) === key).preview ? null : key;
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
// The facts the client already holds. A replaced decision stays replaced in every held copy.
function sourceRecords(summary) {
  const current = summary?.current;
  const rows = [current?.objective, ...(current?.decisions || []), ...(summary?.events || []), ...(summary?.decisions || [])];
  const held = new Map();
  for (const row of rows) {
    if (!row?.source || !threadFactLabel(row)) continue;
    held.set(row.sequence, held.get(row.sequence)?.active === false ? { ...row, active: false } : row);
  }
  return [...held.values()];
}
// Chat draws a check from the current snapshot only; an older revision never comes back with older history.
function chatFacts(summary) {
  const checks = (summary?.current?.checks || []).filter(check => check?.source && check.text);
  return [...sourceRecords(summary), ...checks].sort((a, b) => a.sequence - b.sequence);
}
const factLabel = record => record.kind === 'check' ? (record.state === 'met' ? 'Met' : 'Open') : threadFactLabel(record);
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
// An objective takes its target mark, a check the criteria tick or ring; a decision's dot is drawn by the stylesheet.
function eventMark(doc, record) {
  const mark = doc.createElement('span'); mark.className = 'thread-event-mark'; mark.setAttribute('aria-hidden', 'true');
  if (record.kind === 'objective') mark.append(objectiveMark(doc));
  else if (record.kind === 'check') mark.textContent = record.state === 'met' ? '✓' : '○';
  return mark;
}
function eventLine(doc, record, words) {
  const node = (tag, cls, text) => {
    const element = doc.createElement(tag); element.className = cls;
    if (text != null) element.textContent = text;
    return element;
  };
  const superseded = record.kind === 'decision' && record.active === false;
  const met = record.kind === 'check' && record.state === 'met';
  const line = node(words ? 'details' : 'div', `thread-event-line is-${record.kind}${superseded ? ' superseded' : ''}${met ? ' met' : ''}`);
  const head = node(words ? 'summary' : 'div', 'thread-event-head');
  const copy = node('span', 'thread-event-copy');
  copy.append(node('small', '', factLabel(record)), node('b', '', record.kind === 'decision' ? record.choice : record.text));
  head.append(eventMark(doc, record), copy,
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
      const painted = JSON.stringify([factLabel(record), record.choice ?? record.text, words]);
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

// Saved facts read as lines after their source message.
function paintSourceLines(host, summary, findRow, sourceWords = () => null, hue = null) {
  paintEventLines(host, chatFacts(summary), source => outermostRow(host, findRow(source)), sourceWords, hue);
}

// Lines are not part of the rendered transcript, so it is repainted without them
// and no message row has to move around one.
function repaintKeepingLines(host, repaint) {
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
module.exports = { ledgerSourceId, ledgerJumpId, nativeSourceId, renderedSourceRow, paintSourceLines, repaintKeepingLines };
