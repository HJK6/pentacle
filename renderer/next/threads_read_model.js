'use strict';

// The shared decoder is the sole interpretation of the frozen v1 wire. This
// view adapter keeps the original subject and destination metadata intact.
const {
  decodeThreadList, decodeThreadShow, decodeThreadTimeline, decodeAssistantHomeHistory, decodeThreadTimelineKey,
  hasThreadAppendTarget, threadEntryBody, threadEntryPresentation, decodeThreadMilestone,
} = require('../../pentacle-chat-core/src/services/threadTimeline.ts');
const { readRolling } = require('./thread_review');
const { validTime, advances } = require('./thread_timeline_key');
const { groupThreadsByLane } = require('../../pentacle-chat-core/src/services/threadLaneGroups.ts');
const { threadMarks } = require('../../pentacle-chat-core/src/services/threadMarks.ts');
const { threadListStatusFacts, threadDetailStatusFacts } = require('../../pentacle-chat-core/src/services/threadStatusFacts.ts');
const { localizeUtcInText } = require('../../pentacle-chat-core/src/services/utcProse.ts');
const { readFiling, filingHue } = require('./thread_filing');
const { decodeMessageSummary } = require('../../pentacle-chat-core/src/services/messageSummary.ts');
const { parseDashboardLinkEvent } = require('../../pentacle-chat-core/src/services/dashboardLinks.ts');

function lanePresentation(filing, group) {
  if (!filing) return { lane: 'Lane unavailable', laneState: 'unknown', homeLaneId: null };
  const id = filing.home_lane;
  if (id === null) return { lane: 'No lane', laneState: 'none', homeLaneId: null };
  if (!group.title) {
    return { lane: 'Lane unavailable', laneState: 'unknown', homeLaneId: id };
  }
  return { lane: group.title, laneState: 'known', homeLaneId: id };
}

function currentInventory(inventory, inventoryCurrent) {
  return inventoryCurrent && Array.isArray(inventory?.lanes) ? inventory : undefined;
}

function readThreadList(reply, { inventory, inventoryCurrent = false } = {}) {
  // An invalid optional filing can be discarded for display. The shared
  // decoder still validates the complete row apart from that optional field.
  const list = decodeThreadList(reply) || (Array.isArray(reply?.threads) && decodeThreadList({ ...reply,
    threads: reply.threads.map(row => decodeThreadList({ ...reply, threads: [row] }) ? row : { ...row, filing: undefined }),
  }));
  if (!list) throw new TypeError('Invalid thread list response');
  const groups = groupThreadsByLane(list.threads, currentInventory(inventory, inventoryCurrent));
  const byRow = new Map(groups.flatMap(group => group.rows.map(row => [row, group])));
  const marks = threadMarks(list.threads.map(row => row.thread_id));
  const counts = new Map();
  for (const row of list.threads) counts.set(row.thread_id, (counts.get(row.thread_id) || 0) + 1);
  return list.threads.map(row => {
    const facts = threadListStatusFacts(row);
    const group = byRow.get(row);
    const rolling = counts.get(row.thread_id) === 1 && readRolling(row);
    const filing = counts.get(row.thread_id) === 1 ? readFiling(row) : null;
    const updatedAt = facts.lastVisibleAt === null ? NaN : Date.parse(facts.lastVisibleAt);
    return {
      id: row.thread_id, title: row.title, mark: marks.get(row.thread_id), threadState: row.state,
      canonicalThreadId: row.canonical_thread_id, mergedInto: row.merged_into,
      ...(rolling && { rolling }),
      laneGroupKey: group.key, ...lanePresentation(row.filing, group),
      filing, hue: filingHue(filing, { inventory, inventoryCurrent }),
      lastVisibleAt: facts.lastVisibleAt, waiting: facts.waiting,
      // The row's time is not the preview's own, so only a full UTC date and time shows in the device zone.
      preview: localizeUtcInText(row.status_preview, facts.lastVisibleAt, undefined, undefined, { datedOnly: true }),
      state: facts.waiting === true ? 'ask' : '', listFacts: facts,
      updatedAt: Number.isFinite(updatedAt) ? updatedAt : null,
    };
  });
}

function readTimelinePage(reply, cursor) {
  return presentTimelinePage(decodeThreadTimeline(reply), true, cursor);
}

function readAssistantHistoryPage(reply, sourceId, streamId, anchorKey, cursor) {
  return presentTimelinePage(decodeAssistantHomeHistory(reply, sourceId, streamId, anchorKey), false, cursor);
}

function presentTimelinePage(page, threadMedia, cursor) {
  if (!page) throw new TypeError('Invalid thread timeline response or cursor');
  if (cursor && page.entries.some(row => !advances(cursor,
    [row.happened_at, row.subject_id, row.subject_kind, row.subject_stream])))
    throw new TypeError('Timeline cursor did not advance');
  const known = page.complete !== false && page.history_limited !== true
    && (!page.next_key || validTime(page.next_key[0]));
  return {
    entries: page.entries.map(row => {
      const body = threadEntryBody(row), presentation = threadEntryPresentation(row);
      const milestone = threadMedia && !body.sourceMissing ? decodeThreadMilestone(row.milestone) : null;
      const dashboardLink = presentation === 'reply' && body.full && !body.sourceMissing
        ? parseDashboardLinkEvent({ raw: { dashboard_link: row.dashboard_link } }) : null;
      const summary = presentation === 'input' && body.full && !body.sourceMissing ? decodeMessageSummary(row.summary) : undefined;
      return {
        ...(summary && { summary }),
        identity: [row.subject_kind, row.subject_stream, row.subject_id],
        kind: presentation === 'activity' ? 'event' : presentation,
        ...(threadMedia && presentation === 'input' && body.full && !body.sourceMissing && {
          ...(row.attachments && { attachments: row.attachments }), ...(row.voice && { voice: row.voice }),
          ...(row.subject_kind === 'operator_message' && row.delivery === 'not_delivered' && { delivery: row.delivery }),
        }),
        // Only a full, visible thread publication can carry a film. The
        // shared transcript checks the video facts before drawing the card.
        ...(threadMedia && row.subject_kind === 'publication' && presentation === 'reply'
          && body.full && !body.sourceMissing && !dashboardLink && Array.isArray(row.attachments)
          && row.attachments.length === 1 && row.attachments[0]?.mime === 'video/mp4'
          && { attachments: row.attachments }),
        ...(dashboardLink && { dashboardLink, attachments: Array.isArray(row.attachments)
          ? row.attachments.filter(item => item?.mime === 'image/png' && /^[0-9a-f]{64}$/.test(item.key)) : undefined }),
        text: body.text, fullText: body.full, preview: presentation !== 'activity' && !body.full,
        sourceMissing: body.sourceMissing, happenedAt: row.happened_at, detail: row.detail,
        author: row.author, pointer: row.pointer, requestId: row.request_id,
        subjectKind: row.subject_kind, subjectStream: row.subject_stream, subjectId: row.subject_id,
        ...(milestone && { milestone }),
      };
    }),
    nextKey: page.next_key && page.next_key.slice(),
    hasOlder: known && page.next_key !== null && page.has_more === true,
    exhausted: known && (page.has_more === false || (page.next_key === null && page.has_more === undefined)),
  };
}

function readThreadContext(reply, threadId, { fresh = false, inventory, inventoryCurrent = false,
  factsFresh = false, currentListRow } = {}) {
  const decoded = decodeThreadShow(reply, threadId);
  const show = decoded || decodeThreadShow({ ...reply, filing: undefined }, threadId);
  if (!show) throw new TypeError('Invalid thread show response');
  const allowed = hasThreadAppendTarget(decoded, threadId, fresh);
  const [group] = groupThreadsByLane([show], currentInventory(inventory, inventoryCurrent));
  const filing = readFiling(show);
  const listRow = currentListRow && decodeThreadList({ type: 'thread_ledger.thread.list.ok', threads: [currentListRow] });
  return {
    threadId: show.thread_id, title: show.title, threadState: show.state,
    canonicalThreadId: show.canonical_thread_id, mergedInto: show.merged_into,
    ...lanePresentation(show.filing, group), filing, hue: filingHue(filing, { inventory, inventoryCurrent }),
    detailFacts: threadDetailStatusFacts(listRow?.threads[0], decoded, factsFresh),
    appendProtocol: show.append_protocol,
    appendTarget: allowed && show.append_target
      ? { stream_id: show.append_target.stream_id, generation: show.append_target.generation } : null,
  };
}

module.exports = { readThreadList, readTimelinePage, readThreadContext, readAssistantHistoryPage, decodeThreadTimelineKey };
